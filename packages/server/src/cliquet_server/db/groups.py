"""Groups of people, and the apps shared with them."""

from collections.abc import Collection
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from cliquet_server.identity import login_problem

from .infos import (
    GroupInfo,
    GroupMemberInfo,
    GroupShareInfo,
    PersonGroup,
    Right,
    WaitingMember,
    may,
)
from .refusals import GroupRefused, Raced
from .rows import (
    Records,
    aware,
    changed,
    checked_email,
    checked_role,
    count,
    held_app,
    hold,
    membership_of,
    name_taken,
    owned_app,
    person_info,
)
from .tables import LIVE, App, Group, GroupInvitation, GroupMember, GroupShare, Person, Token
from .tokens import revoke

# The most people a group may hold, those invited and waiting included, and the most groups a
# person may be in, as a member or a manager, accepted or waiting.
MAX_GROUP_MEMBERS = 100
MAX_GROUPS = 20


class GroupRecords(Records):
    """The groups, their members, and the apps shared with them."""

    def make_group(self, name: str, now: datetime, *, by: int | None = None) -> GroupInfo:
        """Make a group named `name`, by the person `by`, who must be allowed to build and
        becomes its first manager, accepted, or with None, by the embedding app: such a group
        has no managers. Raises `GroupRefused` for a name that breaks the logins' rules, or
        that a person or a group has, and for a maker who may not build or is in
        `MAX_GROUPS` groups."""
        aware(now)
        name = _group_name(name)
        try:
            with self._sessions.begin() as session:
                return _group_info(session, _new_group(session, name, now, by))
        except IntegrityError:
            # Another request took the name meanwhile.
            raise _name_refused(name) from None

    def group(self, name: str) -> GroupInfo | None:
        """The group with this name, or None. Who may read what of it is the caller's to
        check, as `GroupInfo` says."""
        with self._sessions.begin() as session:
            row = _group_row(session, name)
            return None if row is None else _group_info(session, row)

    def groups(self, person_id: int) -> list[PersonGroup]:
        """The groups the person is in, accepted or waiting, by name."""
        with self._sessions.begin() as session:
            rows = session.execute(
                select(GroupMember, Group.name)
                .join(Group, Group.id == GroupMember.group_id)
                .where(GroupMember.person_id == person_id)
            )
            found = [
                PersonGroup(
                    name=name,
                    manager=row.manager,
                    accepted=row.accepted_at is not None,
                    since=row.accepted_at or row.created_at,
                )
                for row, name in rows
            ]
            return sorted(found, key=lambda one: one.name)

    def group_inviter(self, person_id: int, name: str) -> str | None:
        """The login of whoever invited the person to the group with this name, while they
        wait to accept it: None once they accepted it, for someone the embedding app added,
        and for a group they aren't in."""
        with self._sessions.begin() as session:
            member = membership_of(session, person_id, name)
            if member is None or member.accepted_at is not None or member.invited_by_id is None:
                return None
            return session.scalar(select(Person.login).where(Person.id == member.invited_by_id))

    def invite_to_group(self, name: str, email: str, now: datetime, *, by: int) -> None:
        """Invite an email to the group, by one of its managers: a known person becomes a
        member who waits to accept it, and an unknown email an invitation, which its first
        sign-in claims. Someone in it already, or invited already, changes nothing. Which of
        these happened is never told, nor anything that would tell it: until they accept,
        the group shows only the email. Raises `GroupRefused` for anyone but a manager, and
        for a group with `MAX_GROUP_MEMBERS` already, whoever the email is: refusing only some
        would tell who is in it."""
        aware(now)
        email = checked_email(email)
        with self._sessions.begin() as session:
            # Before reading who is in it, so that two invitations at once see each other.
            group = _held_group(session, name, by)
            _room_in(session, group)
            person = session.scalar(select(Person).where(Person.email == email, LIVE))
            member = None if person is None else _member_row(session, group.id, person.id)
            if member is not None:
                if member.accepted_at is None:
                    # The email typed last, as a share keeps it.
                    member.email = email
                return
            invited = session.scalar(
                select(GroupInvitation).where(
                    GroupInvitation.group_id == group.id, GroupInvitation.email == email
                )
            )
            # A person in `MAX_GROUPS` groups gets an invitation instead, which a later sign-in
            # claims once they have room: refusing would tell that the email is theirs.
            joins = person is not None and _has_room(session, person)
            if invited is not None and not joins:
                return
            if person is None or not joins:
                session.add(
                    GroupInvitation(
                        group_id=group.id, email=email, invited_by_id=by, created_at=now
                    )
                )
                return
            if invited is not None:
                session.delete(invited)
            session.add(
                GroupMember(
                    group_id=group.id,
                    person_id=person.id,
                    email=email,
                    invited_by_id=by,
                    created_at=now,
                )
            )

    def add_to_group(self, name: str, login: str, now: datetime) -> None:
        """Add the person with this login to the group, accepted, for the embedding app: one
        waiting to accept it accepts it now, and one in it already changes nothing. Raises
        `GroupRefused` when there is no such group or person, or either is full."""
        aware(now)
        with self._sessions.begin() as session:
            group = _held_group(session, name, None)
            _add_accepted(session, group, login, now)

    def set_group_members(self, name: str, logins: Collection[str], now: datetime) -> bool:
        """Make the group's members exactly the people with these logins, for the embedding app:
        those missing are added, accepted, those waiting accept it, and anyone else in it is
        removed, as `leave_group` removes them. The same list again changes nothing. A group
        that isn't there is made first, with no managers, in the same transaction, and True
        says it was. Raises `GroupRefused`, and changes nothing, makes nothing, when the group
        can't be made as `make_group` says, a login is nobody's, or someone added is in
        `MAX_GROUPS` groups, or the list and the group's invitations hold more than
        `MAX_GROUP_MEMBERS`."""
        aware(now)
        name = _group_name(name)
        wanted = {login.strip().lower() for login in logins}
        try:
            return self._set_group_members(name, wanted, now)
        except IntegrityError, Raced:
            # Another request made it or deleted it meanwhile, and nothing was kept: it is set
            # as one found, or as one that isn't there.
            return self._set_group_members(name, wanted, now)

    def _set_group_members(self, name: str, wanted: set[str], now: datetime) -> bool:
        """Set the group's members, as `set_group_members` says, in one transaction."""
        with self._sessions.begin() as session:
            made = _group_row(session, name) is None
            if made:
                try:
                    group = _new_group(session, name, now, None)
                except GroupRefused:
                    if _group_row(session, name) is None:
                        raise
                    raise Raced from None
            else:
                group = _managed(session, name, None)
            hold(session, Group, group.id)
            if _group_row(session, group.name) is None:
                raise Raced
            for member, login in session.execute(
                select(GroupMember, Person.login)
                .join(Person, Person.id == GroupMember.person_id)
                .where(GroupMember.group_id == group.id)
            ).all():
                if login not in wanted:
                    _leave(session, member)
            for login in sorted(wanted):
                _add_accepted(session, group, login, now)
            _settle(session, group)
            return made

    def accept_group(self, person_id: int, name: str, now: datetime) -> bool:
        """Accept the group the person was invited to, so that every app shared with it reaches
        them, now and later. False when no invitation of theirs waits there."""
        aware(now)
        with self._sessions.begin() as session:
            # Before reading it, so that an invitation withdrawn meanwhile is gone.
            hold(session, Person, person_id)
            member = membership_of(session, person_id, name)
            if member is None or member.accepted_at is not None:
                return False
            member.accepted_at = now
            return True

    def decline_group(self, person_id: int, name: str) -> bool:
        """Decline the group the person was invited to. False when no invitation of theirs
        waits there: one who accepted it leaves it with `leave_group`."""
        with self._sessions.begin() as session:
            member = membership_of(session, person_id, name)
            if member is None or member.accepted_at is not None:
                return False
            _leave(session, member)
            return True

    def leave_group(self, person_id: int, name: str) -> bool:
        """Take the person out of the group, accepted or waiting, as `quit_group` says. False
        when they weren't in it."""
        with self._sessions.begin() as session:
            member = membership_of(session, person_id, name)
            if member is None:
                return False
            quit_group(session, member)
            return True

    def remove_from_group(self, name: str, who: str, *, by: int | None) -> bool:
        """Remove someone from the group, by one of its managers, or with `by` None, by the
        embedding app, as `leave_group` does: a member who accepted it, by their login, or
        someone invited who hasn't, by the email the group shows of them. False when nobody
        was there. Raises `GroupRefused` for anyone but a manager, and when there is no such
        group."""
        given = who.strip().lower()
        with self._sessions.begin() as session:
            group = _managed(session, name, by)
            invited = False
            if "@" in given:
                gone = delete(GroupInvitation).where(
                    GroupInvitation.group_id == group.id, GroupInvitation.email == given
                )
                invited = changed(session.execute(gone))
                named = (GroupMember.email == given) & GroupMember.accepted_at.is_(None)
            else:
                person = select(Person.id).where(Person.login == given).scalar_subquery()
                named = GroupMember.person_id == person
                if by is not None:
                    # Who waits shows by email alone, so a manager names only who accepted.
                    named &= GroupMember.accepted_at.is_not(None)
            leaving = session.scalars(
                select(GroupMember).where(GroupMember.group_id == group.id, named)
            ).all()
            for member in leaving:
                _leave(session, member)
            _settle(session, group)
            return invited or bool(leaving)

    def set_manager(self, name: str, login: str, manager: bool, *, by: int) -> None:
        """Make a member who accepted the group one of its managers, or with `manager` False,
        no longer one, by one of its managers. Raises `GroupRefused` for anyone but a manager,
        for someone not in it, and for its last manager, who makes another one first."""
        with self._sessions.begin() as session:
            # So that the managers counted are all there are.
            group = _held_group(session, name, by)
            person = session.scalar(select(Person.id).where(Person.login == login))
            member = None if person is None else _member_row(session, group.id, person)
            if member is None or member.accepted_at is None:
                raise GroupRefused(
                    f"{login} isn't a member of {name}: only a member who accepted it manages it."
                )
            if member.manager and not manager:
                # Every manager accepted the group.
                managers = count(
                    session, GroupMember, GroupMember.group_id == group.id, GroupMember.manager
                )
                if managers == 1:
                    raise GroupRefused(
                        f"{login} is the only manager of {name}: make another member a manager "
                        "first."
                    )
            member.manager = manager

    def delete_group(self, name: str, *, by: int | None = None) -> bool:
        """Delete the group, by one of its managers, or with `by` None, by the embedding app:
        its members, invitations and shares go, and the tokens limited to it are revoked.
        False when there was no such group, for the embedding app. Raises `GroupRefused` for
        anyone but a manager."""
        with self._sessions.begin() as session:
            if by is None and _group_row(session, name) is None:
                return False
            _delete_group(session, _managed(session, name, by))
            return True

    def share_with_group(
        self, owner_login: str, app_name: str, group: str, role: str, now: datetime
    ) -> None:
        """Share the owner's published app with a group they accepted, under `role`: every
        member who accepted it holds the role, now and later, and the owner, who holds every
        role, gains nothing. Shared already, it changes nothing. The caller checks the role
        against the app, as `sharing.share_with_group` does. Raises `GroupRefused` for an app
        not published, and a group the owner isn't a member of: only its members share with
        it."""
        aware(now)
        role = checked_role(role)
        with self._sessions.begin() as session:
            # Before reading the owner's place in the group and what is shared, so that a share
            # takes turns with their removal from it, and with another share.
            app = held_app(session, owner_login, app_name)
            if app.published_at is None:
                raise GroupRefused(
                    f"{owner_login}/{app_name} isn't published yet: publish it before you share it."
                )
            member = membership_of(session, app.owner_id, group)
            if member is None or member.accepted_at is None:
                raise GroupRefused(
                    f"You aren't a member of a group named {group}: only its members share with it."
                )
            found = session.scalar(
                select(GroupShare.id).where(
                    GroupShare.group_id == member.group_id,
                    GroupShare.app_id == app.id,
                    GroupShare.role == role,
                )
            )
            if found is None:
                session.add(
                    GroupShare(
                        group_id=member.group_id,
                        app_id=app.id,
                        role=role,
                        shared_by_id=app.owner_id,
                        created_at=now,
                    )
                )

    def unshare_from_group(
        self, owner_login: str, app_name: str, group: str, role: str | None = None
    ) -> list[str]:
        """Take the owner's app back from a group, as `role` alone or as every role, and give
        the roles taken back: none when nothing was shared. `role` is read as `share_with_group`
        keeps it, and member, as people read `-`, the one role of an app without roles, is
        that one too."""
        roles = None
        if role is not None:
            # Kept stripped; an empty one matches nothing, as before.
            role = role.strip()
            roles = {role, "-"} if role == "member" else {role}
        with self._sessions.begin() as session:
            app = owned_app(session, owner_login, app_name)
            row = _group_row(session, group)
            if row is None:
                return []
            query = select(GroupShare).where(
                GroupShare.group_id == row.id, GroupShare.app_id == app.id
            )
            if roles is not None:
                query = query.where(GroupShare.role.in_(roles))
            shares = session.scalars(query).all()
            for share in shares:
                session.delete(share)
            return sorted(share.role for share in shares)


def _group_name(name: str) -> str:
    """A group's name as it is kept. Raises `GroupRefused` when it breaks the logins' rules."""
    name = name.strip().lower()
    if (problem := login_problem(name, "group name")) is not None:
        raise GroupRefused(problem)
    return name


def _name_refused(name: str) -> GroupRefused:
    """Why a group can't take a name a person or a group has."""
    return GroupRefused(f"The name {name!r} is taken: choose another one.")


def _new_group(session: Session, name: str, now: datetime, by: int | None) -> Group:
    """Make a group, as `Database.make_group` says, its name already checked. Raises
    `GroupRefused`, and `IntegrityError` when another request takes the name meanwhile."""
    if name_taken(session, name):
        raise _name_refused(name)
    if by is not None:
        maker = session.get(Person, by)
        if maker is None or not may(person_info(maker), Right.BUILD):
            raise GroupRefused(
                "Making a group isn't open to you on this server, as building apps isn't: "
                "ask its operator."
            )
        if not _has_room(session, maker):
            raise GroupRefused(
                f"You are in {MAX_GROUPS} groups, the most a person may be in: leave one first."
            )
    group = Group(name=name, made_by_id=by, created_at=now)
    session.add(group)
    session.flush()
    if by is not None:
        session.add(
            GroupMember(
                group_id=group.id, person_id=by, manager=True, accepted_at=now, created_at=now
            )
        )
        session.flush()
    return group


def _group_row(session: Session, name: str) -> Group | None:
    """The group with this name, or None."""
    return session.scalar(select(Group).where(Group.name == name))


def _member_row(session: Session, group_id: int, person_id: int) -> GroupMember | None:
    """The person's place in the group, accepted or waiting, if they have one."""
    return session.scalar(
        select(GroupMember).where(
            GroupMember.group_id == group_id, GroupMember.person_id == person_id
        )
    )


def _managed(session: Session, name: str, by: int | None) -> Group:
    """The group with this name, for one of its managers, `by`, to change, or with None, for
    the embedding app. Raises `GroupRefused` for anyone else, and when there is no such
    group: one the person isn't in reads as missing."""
    group = _group_row(session, name)
    if by is None:
        if group is None:
            raise GroupRefused(f"There is no group {name} here: make it first.")
        return group
    member = None if group is None else _member_row(session, group.id, by)
    if group is None or member is None or member.accepted_at is None:
        raise GroupRefused(f"You aren't a member of a group named {name}: check its name.")
    if not member.manager:
        raise GroupRefused(f"Only a manager of {name} may do that: ask one of them.")
    return group


def _held_group(session: Session, name: str, by: int | None) -> Group:
    """The group `_managed` finds, held and read again as `held_app` does an app."""
    hold(session, Group, _managed(session, name, by).id)
    return _managed(session, name, by)


def _room_in(session: Session, group: Group) -> None:
    """Raise `GroupRefused` when the group holds `MAX_GROUP_MEMBERS` people, those waiting
    and those invited by an email with no account included. It holds the group's row, so that
    two people added at once count each other."""
    hold(session, Group, group.id)
    members = count(session, GroupMember, GroupMember.group_id == group.id)
    invited = count(session, GroupInvitation, GroupInvitation.group_id == group.id)
    if members + invited >= MAX_GROUP_MEMBERS:
        raise GroupRefused(
            f"{group.name} has {MAX_GROUP_MEMBERS} members and invitations, the most a group "
            "may have: remove one first."
        )


def _has_room(session: Session, person: Person) -> bool:
    """Whether the person is in fewer than `MAX_GROUPS` groups, accepted or waiting. It holds
    the person's row, so that two groups added at once count each other."""
    hold(session, Person, person.id)
    return count(session, GroupMember, GroupMember.person_id == person.id) < MAX_GROUPS


def _add_accepted(session: Session, group: Group, login: str, now: datetime) -> None:
    """Add the person with this login to the group, accepted, as `Database.add_to_group`
    says."""
    person = session.scalar(select(Person).where(Person.login == login, LIVE))
    if person is None:
        raise GroupRefused(f"Nobody has the login {login!r} here: make the account first.")
    # Before reading who is in it, so that two adds at once see each other.
    hold(session, Group, group.id)
    member = _member_row(session, group.id, person.id)
    if member is not None:
        if member.accepted_at is None:
            member.accepted_at = now
        return
    if person.email is not None:
        # Their own invitation makes room for them: they take its place.
        session.execute(
            delete(GroupInvitation).where(
                GroupInvitation.group_id == group.id, GroupInvitation.email == person.email
            )
        )
    _room_in(session, group)
    if not _has_room(session, person):
        raise GroupRefused(
            f"{login} is in {MAX_GROUPS} groups, the most a person may be in: take them out of "
            "one first."
        )
    session.add(
        GroupMember(group_id=group.id, person_id=person.id, accepted_at=now, created_at=now)
    )
    session.flush()


def claim_groups(session: Session, person_id: int, email: str) -> None:
    """Turn the invitations to groups for the person's email into places to accept, each as
    the manager made it, while they have room."""
    person = session.get_one(Person, person_id)
    # By group, so that two claims at once hold their groups in the same order.
    invitations = (
        select(GroupInvitation)
        .where(GroupInvitation.email == email)
        .order_by(GroupInvitation.group_id)
    )
    for invitation in session.scalars(invitations).all():
        # Before reading who is in it, so that two sign-ins at once, or an invitation made
        # meanwhile, see each other.
        hold(session, Group, invitation.group_id)
        member = _member_row(session, invitation.group_id, person_id)
        if member is None and not _has_room(session, person):
            continue
        # The delete is the check: an invitation another sign-in claimed, or a manager
        # withdrew, since it was read gives nothing.
        taken = delete(GroupInvitation).where(GroupInvitation.id == invitation.id)
        if not changed(session.execute(taken)):
            continue
        if member is None:
            session.add(
                GroupMember(
                    group_id=invitation.group_id,
                    person_id=person_id,
                    email=invitation.email,
                    invited_by_id=invitation.invited_by_id,
                    created_at=invitation.created_at,
                )
            )
        session.flush()


def quit_group(session: Session, member: GroupMember) -> None:
    """Take a person out of a group, as `_leave` says, then settle it, as `_settle` does."""
    group = session.get_one(Group, member.group_id)
    _leave(session, member)
    _settle(session, group)


def _leave(session: Session, member: GroupMember) -> None:
    """Take a person out of a group, at once: from their next call, they reach nothing
    through it. The shares of their apps with it go, as only members share with it, and their
    tokens limited to it are revoked. The caller then settles the group, with `_settle`."""
    owned = select(App.id).where(App.owner_id == member.person_id)
    session.execute(
        delete(GroupShare).where(
            GroupShare.group_id == member.group_id, GroupShare.app_id.in_(owned)
        )
    )
    tokens = select(Token).where(
        Token.person_id == member.person_id, Token.group_id == member.group_id
    )
    for token in session.scalars(tokens).all():
        revoke(session, token)
    session.delete(member)
    session.flush()


def _settle(session: Session, group: Group) -> None:
    """Keep a group a person made managed once someone left it: with nobody left who
    accepted it, it is deleted, and with no manager, the member who accepted it first becomes
    one. One the embedding app made has no managers, and is left as it is."""
    if group.made_by_id is None:
        return
    accepted = session.scalars(
        select(GroupMember)
        .where(GroupMember.group_id == group.id, GroupMember.accepted_at.is_not(None))
        .order_by(GroupMember.accepted_at, GroupMember.id)
    ).all()
    if not accepted:
        _delete_group(session, group)
    elif not any(one.manager for one in accepted):
        accepted[0].manager = True


def _delete_group(session: Session, group: Group) -> None:
    """Delete a group: its members, invitations and shares go, the tokens limited to it are
    revoked, and the drafts its tokens started are no longer its."""
    for table in (GroupShare, GroupInvitation, GroupMember):
        session.execute(delete(table).where(table.group_id == group.id))
    for token in session.scalars(select(Token).where(Token.group_id == group.id)).all():
        revoke(session, token)
    session.execute(
        update(App).where(App.made_for_group_id == group.id).values(made_for_group_id=None)
    )
    session.delete(group)
    session.flush()


def _group_info(session: Session, group: Group) -> GroupInfo:
    """The group as `GroupInfo` says, read in a few queries."""
    made_by = None
    if group.made_by_id is not None:
        made_by = session.scalar(select(Person.login).where(Person.id == group.made_by_id))
    members, waiting = [], []
    rows = session.execute(
        select(GroupMember, Person.login)
        .join(Person, Person.id == GroupMember.person_id)
        .where(GroupMember.group_id == group.id)
    )
    for member, login in rows:
        if member.accepted_at is not None:
            members.append(GroupMemberInfo(login, member.manager, member.accepted_at))
        else:
            # Shown by the email the manager typed, as an invitation is.
            waiting.append(WaitingMember(member.email or "", member.created_at))
    invited = session.scalars(select(GroupInvitation).where(GroupInvitation.group_id == group.id))
    waiting += [WaitingMember(one.email, one.created_at) for one in invited]
    owner = aliased(Person)
    shares = [
        GroupShareInfo(login, name, role)
        for login, name, role in session.execute(
            select(owner.login, App.name, GroupShare.role)
            .select_from(GroupShare)
            .join(App, App.id == GroupShare.app_id)
            .join(owner, owner.id == App.owner_id)
            .where(GroupShare.group_id == group.id)
        )
    ]
    return GroupInfo(
        name=group.name,
        made_by=made_by,
        created_at=group.created_at,
        members=tuple(sorted(members, key=lambda one: one.login)),
        waiting=tuple(sorted(waiting, key=lambda one: one.email)),
        shares=tuple(sorted(shares, key=lambda one: (one.login, one.name, one.role))),
    )
