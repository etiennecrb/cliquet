"""Sharing an app with a person: its members, the shares that wait for them to accept, and the
invitations that wait for the first sign-in with an email."""

from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .groups import claim_groups
from .infos import InvitationInfo, MembershipInfo, PendingShare, PersonInfo, Shared, WaitingShare
from .rows import (
    Records,
    app_row,
    aware,
    changed,
    checked_email,
    checked_role,
    found_app,
    held_app,
    hold,
    owned_app,
    person_info,
)
from .tables import App, Invitation, Membership, Person, Share


class SharingRecords(Records):
    """The members of the apps, and what waits for someone to join them."""

    def members(self, app_login: str, app_name: str) -> list[MembershipInfo]:
        """The app's members, by login, one for each role they hold."""
        with self._sessions.begin() as session:
            app = found_app(session, app_login, app_name)
            rows = session.execute(
                select(Person, Membership.role)
                .join(Membership, Membership.person_id == Person.id)
                .where(Membership.app_id == app.id)
                .order_by(Person.login, Membership.role)
            )
            return [MembershipInfo(person_info(person), role) for person, role in rows]

    def share(
        self,
        owner_login: str,
        app_name: str,
        email: str,
        role: str,
        now: datetime,
    ) -> Shared:
        """Share a role with an email: a known person gets a share to accept, and an unknown
        email an invitation. Nothing changes for the owner, which says so, or for a role the
        person holds or that already waits for them. Which of these happened is never said:
        until a share is accepted, its owner knows only the email."""
        aware(now)
        email = checked_email(email)
        role = checked_role(role)
        with self._sessions.begin() as session:
            # Before writing the share or the invitation, as a sign-in that claims one does, so
            # that the two take turns.
            app = held_app(session, owner_login, app_name)
            if email == _owner_email(session, app):
                return "owner"
            person = session.scalar(select(Person).where(Person.email == email))
            if person is None:
                _add_invitation(session, app, email, role, now)
                return "shared"
            if person.login == owner_login:
                return "owner"
            _add_share(session, person.id, app.id, email, role, now)
            session.execute(
                delete(Invitation).where(
                    Invitation.app_id == app.id,
                    Invitation.email == email,
                    Invitation.role == role,
                )
            )
            return "shared"

    def accept_share(
        self, person_id: int, app_login: str, app_name: str, now: datetime
    ) -> list[str]:
        """Accept every role of a published app shared with this person, and return them: none
        when nothing waits for them there. A share of an app not published yet isn't shown, so
        it can't be accepted either."""
        aware(now)
        with self._sessions.begin() as session:
            app = app_row(session, app_login, app_name)
            if app is None or app.published_at is None:
                return []
            # The delete is the check: a share taken back, or accepted by another request,
            # since the app was read gives nothing.
            taken = delete(Share).where(Share.person_id == person_id, Share.app_id == app.id)
            roles = sorted(session.scalars(taken.returning(Share.role)))
            for role in roles:
                if _membership(session, person_id, app.id, role) is None:
                    session.add(
                        Membership(person_id=person_id, app_id=app.id, role=role, created_at=now)
                    )
            return roles

    def decline_share(self, person_id: int, app_login: str, app_name: str) -> bool:
        """Drop every role of an app shared with this person. True when one waited."""
        with self._sessions.begin() as session:
            app = app_row(session, app_login, app_name)
            if app is None:
                return False
            waiting = delete(Share).where(Share.person_id == person_id, Share.app_id == app.id)
            return changed(session.execute(waiting))

    def pending_shares(self, person_id: int) -> list[PendingShare]:
        """The shares of published apps waiting for this person to accept them, by app."""
        with self._sessions.begin() as session:
            rows = session.execute(
                select(Person.login, App.name, Share.role)
                .select_from(Share)
                .join(App, Share.app_id == App.id)
                .join(Person, App.owner_id == Person.id)
                .where(Share.person_id == person_id, App.published_at.is_not(None))
                .order_by(Person.login, App.name, Share.role)
            )
            return [PendingShare(login, name, role) for login, name, role in rows]

    def waiting_shares(self, app_login: str, app_name: str) -> list[WaitingShare]:
        """The shares of an app that their people haven't accepted yet, by email and role."""
        with self._sessions.begin() as session:
            app = found_app(session, app_login, app_name)
            rows = session.execute(
                select(Share, Person)
                .join(Person, Share.person_id == Person.id)
                .where(Share.app_id == app.id)
                .order_by(Share.email, Share.role)
            )
            return [
                WaitingShare(share.email, person_info(person), share.role) for share, person in rows
            ]

    def pending_invitations(self, app_login: str, app_name: str) -> list[InvitationInfo]:
        """Invitations waiting for this app, sorted by email and role."""
        with self._sessions.begin() as session:
            app = found_app(session, app_login, app_name)
            rows = session.execute(
                select(Invitation.email, Invitation.role)
                .where(Invitation.app_id == app.id)
                .order_by(Invitation.email, Invitation.role)
            )
            return [InvitationInfo(email, role) for email, role in rows]

    def claim_invitations(self, person: PersonInfo, now: datetime) -> list[PendingShare]:
        """Turn this person's invitations into shares for them to accept, and those to groups
        into places in them to accept, and give the shares; safe to call twice, even at once.
        An invitation to a group stays while they are in `MAX_GROUPS` groups, for a later
        sign-in."""
        aware(now)
        if person.email is None:
            return []
        with self._sessions.begin() as session:
            # By app, so that two claims at once hold their apps in the same order.
            rows = session.execute(
                select(Invitation, App, Person)
                .join(App, Invitation.app_id == App.id)
                .join(Person, App.owner_id == Person.id)
                .where(Invitation.email == person.email)
                .order_by(App.id)
            ).all()
            claimed: list[PendingShare] = []
            for invitation, app_row, owner in rows:
                # Two sign-ins at once take the app's invitations in turn.
                hold(session, App, app_row.id)
                # The delete is the check: an invitation another sign-in claimed, or its owner
                # withdrew, since it was read gives nothing.
                taken = delete(Invitation).where(Invitation.id == invitation.id)
                if not changed(session.execute(taken)):
                    continue
                if owner.id != person.id:
                    _add_share(
                        session, person.id, app_row.id, invitation.email, invitation.role, now
                    )
                    claimed.append(PendingShare(owner.login, app_row.name, invitation.role))
            claim_groups(session, person.id, person.email)
            return claimed

    def remove_member(
        self, owner_login: str, app_name: str, person_id: int, role: str | None = None
    ) -> None:
        """Remove one person's memberships and the shares waiting for them, or only their
        membership as `role`; the owner cannot remove themselves."""
        with self._sessions.begin() as session:
            app = owned_app(session, owner_login, app_name)
            person = session.get(Person, person_id)
            if person is None:
                return
            if person.login == owner_login:
                raise ValueError("the owner cannot be removed from their own app")
            # The shares first: one accepted meanwhile is then a membership, removed with the
            # others.
            if role is None:
                session.execute(
                    delete(Share).where(Share.app_id == app.id, Share.person_id == person_id)
                )
            held = delete(Membership).where(
                Membership.app_id == app.id, Membership.person_id == person_id
            )
            session.execute(held if role is None else held.where(Membership.role == role))

    def remove_share(self, owner_login: str, app_name: str, person_id: int, role: str) -> None:
        """Remove a share its person hasn't accepted yet."""
        with self._sessions.begin() as session:
            app = owned_app(session, owner_login, app_name)
            session.execute(
                delete(Share).where(
                    Share.app_id == app.id, Share.person_id == person_id, Share.role == role
                )
            )

    def remove_invitation(self, owner_login: str, app_name: str, email: str, role: str) -> None:
        """Remove a pending invitation."""
        email = checked_email(email)
        with self._sessions.begin() as session:
            app = owned_app(session, owner_login, app_name)
            session.execute(
                delete(Invitation).where(
                    Invitation.app_id == app.id,
                    Invitation.email == email,
                    Invitation.role == role,
                )
            )


def _owner_email(session: Session, app: App) -> str:
    """The email of the app's owner when a person row records it, else an impossible value."""
    owner = session.get(Person, app.owner_id)
    return owner.email or "" if owner is not None else ""


def _membership(session: Session, person_id: int, app_id: int, role: str) -> Membership | None:
    """The person's membership of one role of an app, if they hold it."""
    return session.scalar(
        select(Membership).where(
            Membership.person_id == person_id,
            Membership.app_id == app_id,
            Membership.role == role,
        )
    )


def _add_share(
    session: Session, person_id: int, app_id: int, email: str, role: str, now: datetime
) -> None:
    """A share to accept, with the email it was shared with, unless the person holds the role
    already. One that waits already keeps the email typed last."""
    waiting = session.scalar(
        select(Share).where(
            Share.person_id == person_id, Share.app_id == app_id, Share.role == role
        )
    )
    if waiting is not None:
        waiting.email = email
    elif _membership(session, person_id, app_id, role) is None:
        session.add(
            Share(person_id=person_id, app_id=app_id, role=role, created_at=now, email=email)
        )


def _add_invitation(session: Session, app: App, email: str, role: str, now: datetime) -> None:
    """An invitation to the app for an email no account has, unless it waits already."""
    found = session.scalar(
        select(Invitation).where(
            Invitation.app_id == app.id,
            Invitation.email == email,
            Invitation.role == role,
        )
    )
    if found is None:
        session.add(Invitation(app_id=app.id, email=email, role=role, created_at=now))
