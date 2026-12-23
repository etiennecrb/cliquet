"""People: their login, their identity and email, their rights, and the end of their
account."""

import json
import re
from datetime import datetime
from typing import Any

from sqlalchemy import delete, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cliquet_server.identity import login_problem

from .access import drop_access
from .groups import quit_group
from .infos import Forgotten, PersonInfo, Right, may
from .refusals import AccountDeleted, EmailTaken, LoginRefused, LoginTaken, account_deleted
from .rows import (
    Records,
    aware,
    checked_email,
    exists,
    hold,
    hold_names,
    name_taken,
    person_info,
)
from .tables import (
    LIVE,
    App,
    GroupInvitation,
    GroupMember,
    Invitation,
    Membership,
    Person,
    SandboxOwner,
    Share,
    Token,
    TokenApp,
)

# What a kept login may be, some made before today's rules: a new one follows
# `identity.login_problem`, which refuses more.
LOGIN = re.compile(r"^[a-z0-9][a-z0-9-]{0,38}$")
# The identity of an account the app Cliquet is embedded in makes: this issuer, and this
# prefix and the login as its subject, as the development login's is `cliquet://dev`.
EMBED_ISSUER = "cliquet://embed"
EMBED_SUBJECT = "embed:"


class PersonRecords(Records):
    """The people, by their login, their identity, their email or their id."""

    def person_for(
        self,
        issuer: str,
        subject: str,
        email: str | None,
        login: str,
        now: datetime,
        *,
        builds: bool = False,
    ) -> PersonInfo:
        """Find the person for an identity, as `known_person` does, or make them with `login`
        and `email`, the one the sign-in provider verified. With none, the person has no email
        until it verifies one, and claims nothing by it.

        The first person the server ever has may build, and so does every new one when
        `builds`.

        Raises `LoginRefused` when the login breaks the rules a chosen one follows,
        `LoginTaken` when someone else or a group has it, and `AccountDeleted` when it was a
        deleted account's, with the same words as someone else's, so a stranger never learns
        of the deletion. Raises `EmailTaken` as `known_person` does.
        """
        aware(now)
        email = checked_email(email) if email is not None else None
        login = login.strip().lower()
        try:
            with self._sessions.begin() as session:
                # Before reading anyone, so that whoever signs up at the same time is seen.
                hold_names(session)
                person = _known_person(session, issuer, subject, email, now)
                if person is not None:
                    return person_info(person)
                _check_free(session, login)
                # The first person a server ever has is the one who set it up: they may build,
                # with no command to run. A deleted account's row counts, so it happens once.
                first = not exists(session, select(Person.id))
                person = Person(
                    issuer=issuer,
                    subject=subject,
                    email=email,
                    login=login,
                    created_at=now,
                    rights=json.dumps([Right.BUILD] if first or builds else []),
                    email_verified=email is not None,
                )
                session.add(person)
                session.flush()
                return person_info(person)
        except IntegrityError:
            # A sign-in verified this email for someone else meanwhile, which holds no name.
            raise EmailTaken(f"another identity already uses the email {email!r}") from None

    def known_person(
        self, issuer: str, subject: str, email: str | None, now: datetime
    ) -> PersonInfo | None:
        """The person for an identity, or None when it is new. With `email`, the one the
        sign-in provider verified, it is kept up to date, and the person's email is verified.

        An imported owner with no identity yet is claimed by the email saved for them, and so
        is a person whose identity a provider move cleared. A new identity has no person until
        it chooses a login, with `person_for`. A person with no email whose verified one
        another account has keeps none, unless that account waits for it and theirs holds
        nothing: they are then that account from now on, theirs closed, as `_known_person`
        says.
        """
        aware(now)
        email = checked_email(email) if email is not None else None
        with self._sessions.begin() as session:
            person = _known_person(session, issuer, subject, email, now)
            return person_info(person) if person is not None else None

    def embedded_person(
        self, login: str, email: str, now: datetime, *, builds: bool
    ) -> tuple[PersonInfo, bool]:
        """The account the embedding app makes for `login`, with `email`, which it vouches
        for, and whether it was made now: it may build exactly when `builds`, whether or not
        it is the server's first person. The same login and email again find the same account.
        An account with no identity that waits for that email under that login, as
        `cliquet-server import --owner --email` makes, takes the embedding app's identity, and
        so does one with no email, as `import --owner` alone makes, with this email.

        Raises `ValueError` for an email that isn't one, `LoginRefused` for a login that
        breaks the rules a chosen one follows, `AccountDeleted` for a deleted account's,
        `LoginTaken` when an account the embedding app didn't make has it, or one with
        another email, and `EmailTaken` when another account has the email.
        """
        aware(now)
        email = checked_email(email)
        subject = f"{EMBED_SUBJECT}{login}"
        taken = f"Another account already has the email {email!r}: give each person their own."
        try:
            with self._sessions.begin() as session:
                # Before reading anyone, so that only one of two calls says it made the account.
                hold_names(session)
                holder = _person_row(session, login)
                if holder is not None:
                    _embeddable(holder, email, subject)
                try:
                    person = _known_person(session, EMBED_ISSUER, subject, email, now)
                except EmailTaken:
                    raise EmailTaken(taken) from None
                if person is None:
                    person = person_for_login(session, login, now, email)
                    person.issuer, person.subject = EMBED_ISSUER, subject
                    person.email_verified = True
                elif person.login != login:
                    # An account waiting for the email under another login: left as it was.
                    raise EmailTaken(
                        f"The account {person.login} already has the email {email!r}, and waits "
                        f"for it: make the account with the login {person.login} to take it over."
                    )
        except IntegrityError:
            # A sign-in verified the email for someone else meanwhile, which holds no name.
            raise EmailTaken(taken) from None
        right = self.grant if builds else self.withdraw
        return right(login, Right.BUILD), holder is None

    def had_people(self) -> bool:
        """Whether the server has ever had a person, a deleted account included: if not, the
        next one made may build."""
        with self._sessions.begin() as session:
            return exists(session, select(Person.id))

    def name_taken(self, name: str) -> bool:
        """Whether a person has or had `name` as their login, or a group has it as its name:
        logins and groups' names are one namespace."""
        with self._sessions.begin() as session:
            return name_taken(session, name)

    def person_by_login(self, login: str) -> PersonInfo | None:
        """The person with this login, if any and their account wasn't deleted."""
        return self._person(Person.login == login, LIVE)

    def person_by_email(self, email: str) -> PersonInfo | None:
        """The person with this email, if any and their account wasn't deleted."""
        return self._person(Person.email == checked_email(email), LIVE)

    def person_by_id(self, person_id: int) -> PersonInfo | None:
        """The person with this id, if any and their account wasn't deleted."""
        return self._person(Person.id == person_id, LIVE)

    def person_by_identity(self, issuer: str, subject: str) -> PersonInfo | None:
        """The person with this provider identity, if any and their account wasn't deleted."""
        return self._person(Person.issuer == issuer, Person.subject == subject, LIVE)

    def account(self, login: str) -> PersonInfo | None:
        """Whoever has or had this login, a deleted account too, or None when nobody did."""
        return self._person(Person.login == login)

    def _person(self, *where: Any) -> PersonInfo | None:
        """The one person `where` picks, or None."""
        with self._sessions.begin() as session:
            person = session.scalar(select(Person).where(*where))
            return None if person is None else person_info(person)

    def grant(self, login: str, right: Right) -> PersonInfo:
        """Grant the person with this login a right, kept until it is withdrawn."""
        return self._set_right(login, right, held=True)

    def withdraw(self, login: str, right: Right) -> PersonInfo:
        """Withdraw a right from the person with this login, if they hold it."""
        return self._set_right(login, right, held=False)

    def _set_right(self, login: str, right: Right, *, held: bool) -> PersonInfo:
        """Grant or withdraw a right. Raises ValueError when nobody has this login."""
        with self._sessions.begin() as session:
            person = _person_row(session, login)
            if person is None:
                raise ValueError(
                    f"Nobody has the login {login!r} on this server: check it, or wait until "
                    "they have signed in and chosen it."
                )
            if person.deleted_at is not None:
                raise account_deleted(login)
            if (right in person_info(person).rights) is held:
                return person_info(person)
            # So that a right granted or withdrawn meanwhile is kept.
            hold(session, Person, person.id)
            session.refresh(person)
            rights = person_info(person).rights
            person.rights = json.dumps(sorted(rights | {right} if held else rights - {right}))
            return person_info(person)

    def logins_with(self, right: Right) -> frozenset[str]:
        """The logins of the people who hold a right, deleted accounts left out."""
        with self._sessions.begin() as session:
            people = session.scalars(select(Person).where(LIVE))
            return frozenset(person.login for person in people if may(person_info(person), right))

    def note_apps_used(self, login: str, now: datetime) -> None:
        """Keep `now` as when the owner's apps or the builder were last used, unless their
        account was deleted."""
        aware(now)
        with self._sessions.begin() as session:
            person = session.scalar(select(Person).where(Person.login == login, LIVE))
            if person is not None:
                person.apps_last_used_at = now

    def apps_used_since(self, since: datetime) -> list[str]:
        """The owners whose apps or builder were used since `since`, the most recent first."""
        aware(since)
        with self._sessions.begin() as session:
            query = (
                select(Person.login)
                .where(Person.apps_last_used_at >= since, LIVE)
                .order_by(Person.apps_last_used_at.desc(), Person.login)
            )
            return list(session.scalars(query))

    def close_account(self, login: str, now: datetime) -> Forgotten | None:
        """Close the account with this login, as the first step of deleting it, and say what
        was forgotten of its identity. None when nobody ever had the login.

        In one transaction: the person's tokens, memberships and shares go, the invitations
        for their email, their place in each group, as leaving it does, and everyone's access
        to the apps they own, so nobody reaches those apps while their files are removed.
        Their identity, email, rights and last use are cleared, and the row is kept, deleted,
        as a tombstone that reserves the login. Safe to run again: it then forgets nothing
        more.
        """
        aware(now)
        with self._sessions.begin() as session:
            person = _person_row(session, login)
            return _close(session, person, now) if person is not None else None

    def deleted_logins(self) -> list[str]:
        """The logins of every deleted account, sorted."""
        with self._sessions.begin() as session:
            query = select(Person.login).where(Person.deleted_at.is_not(None))
            return list(session.scalars(query.order_by(Person.login)))

    def deleted_logins_with_rows(self) -> list[str]:
        """The logins of the deleted accounts that still have an app, or a sandbox they are
        assigned to, which a stopped deletion left, sorted."""
        with self._sessions.begin() as session:
            app = select(App.id).where(App.owner_id == Person.id).exists()
            sandbox = (
                select(SandboxOwner.owner_id).where(SandboxOwner.owner_id == Person.id).exists()
            )
            query = select(Person.login).where(Person.deleted_at.is_not(None), or_(app, sandbox))
            return list(session.scalars(query.order_by(Person.login)))


def _person_row(session: Session, login: str) -> Person | None:
    """The person with this login, a deleted account's too, or None."""
    return session.scalar(select(Person).where(Person.login == login))


def _known_person(
    session: Session, issuer: str, subject: str, email: str | None, now: datetime
) -> Person | None:
    """The person row for an identity, or with `email`, a verified one, the account waiting
    for it: an imported owner with no identity yet, or a person whose identity a provider move
    cleared. Raises `EmailTaken` when another identity has that email, as a new one can't
    claim it, or when another person has it and the person has one already.

    A person with no email whose verified one another person has is never refused: their
    email is verified. When the other is the account waiting for it, and the person's own
    holds nothing, the person becomes the waiting one, as `_join` says. Otherwise both are
    kept, and the person keeps no email."""
    if not issuer.strip() or not subject.strip():
        raise ValueError("a person needs an issuer and a subject")
    person = session.scalar(
        select(Person).where(Person.issuer == issuer, Person.subject == subject, LIVE)
    )
    if email is None:
        return person
    other = session.scalar(select(Person).where(Person.email == email, LIVE))
    if person is not None:
        if other is not None and other.id != person.id:
            if person.email is not None:
                raise EmailTaken(f"another person already uses the email {email!r}")
            if _waiting(other) and _holds_nothing(session, person.id):
                return _join(session, person, other, now)
        else:
            person.email = email
        person.email_verified = True
        return person
    if other is None:
        return None
    if not _waiting(other):
        raise EmailTaken(f"another identity already uses the email {email!r}")
    other.issuer = issuer
    other.subject = subject
    other.email_verified = True
    return other


def _embeddable(holder: Person, email: str, subject: str) -> None:
    """Refuse to make the embedding app's account where `holder` has its login, unless it is
    that account already, or one waiting for its identity, both with `email`, or one waiting
    with no email, as `cliquet-server import --owner` makes, which takes it. Raises
    `AccountDeleted` and `LoginTaken`, with what to do."""
    login = holder.login
    if holder.deleted_at is not None:
        raise account_deleted(login)
    if (holder.issuer, holder.subject) not in ((EMBED_ISSUER, subject), (None, None)):
        raise LoginTaken(
            f"The account {login} wasn't made by the embedding app, and is not its to take: "
            "use another login."
        )
    if holder.email != email and not (_waiting(holder) and holder.email is None):
        raise LoginTaken(
            f"The account {login} has another email, which can't change here: send its own "
            "email, or use another login."
        )


def _waiting(person: Person) -> bool:
    """Whether the person has no identity, and so waits for a sign-in with their email."""
    return person.issuer is None and person.subject is None


def _holds_nothing(session: Session, person_id: int) -> bool:
    """Whether the person owns no app, a draft included, and holds no membership, share,
    place in a group or token: nothing that deleting their account would lose."""
    held = (
        select(App.id).where(App.owner_id == person_id),
        select(Membership.id).where(Membership.person_id == person_id),
        select(Share.id).where(Share.person_id == person_id),
        select(GroupMember.id).where(GroupMember.person_id == person_id),
        select(Token.id).where(Token.person_id == person_id),
    )
    return not any(exists(session, query) for query in held)


def _join(session: Session, person: Person, waiting: Person, now: datetime) -> Person:
    """Give the account `waiting` for the person's verified email their identity and their
    rights, and close theirs, which holds nothing, as deleting an account does: its login
    stays reserved, and a session that holds its id finds nobody."""
    identity = person.issuer, person.subject
    rights = person_info(person).rights | person_info(waiting).rights
    _close(session, person, now)
    # The identity is free before the waiting account takes it.
    session.flush()
    waiting.issuer, waiting.subject = identity
    waiting.email_verified = True
    waiting.rights = json.dumps(sorted(rights))
    return waiting


def person_for_login(
    session: Session, login: str, now: datetime, email: str | None = None
) -> Person:
    """The person row for an owner login, made with no provider identity when it is new.

    A new login follows the rules a chosen one does, and is no group's name, or raises
    `LoginTaken`. With `email`, a person with no identity yet waits for that email. A deleted
    account's login is refused with `AccountDeleted`.
    """
    person = _person_row(session, login)
    if person is None:
        # Looked for again once nobody else can take the login.
        hold_names(session)
        person = _person_row(session, login)
    if person is not None and person.deleted_at is not None:
        raise account_deleted(login)
    if email is not None and (person is None or person.email != email):
        if person is not None and person.issuer is not None:
            raise ValueError(f"{login} has already signed in: leave out --email")
        other = session.scalar(select(Person).where(Person.email == email))
        if other is not None:
            raise ValueError(f"another person already uses the email {email!r}")
    if person is None:
        refusal = login_problem(login)
        if refusal is not None:
            raise LoginRefused(refusal)
        if name_taken(session, login):
            raise _taken_by_group(login)
        person = Person(login=login, email=email, created_at=now)
        session.add(person)
        session.flush()
    elif email is not None and person.issuer is None:
        person.email = email
    return person


def _close(session: Session, person: Person, now: datetime) -> Forgotten:
    """Close the person's account, as `Database.close_account` says, and say what was
    forgotten of their identity."""
    forgotten = Forgotten(person.issuer, person.subject, person.email)
    if person.deleted_at is None:
        person.deleted_at = now
    tokens = select(Token.id).where(Token.person_id == person.id)
    session.execute(delete(TokenApp).where(TokenApp.token_id.in_(tokens)))
    session.execute(delete(Token).where(Token.person_id == person.id))
    session.execute(delete(Membership).where(Membership.person_id == person.id))
    session.execute(delete(Share).where(Share.person_id == person.id))
    if person.email is not None:
        session.execute(delete(Invitation).where(Invitation.email == person.email))
        session.execute(delete(GroupInvitation).where(GroupInvitation.email == person.email))
    for member in session.scalars(
        select(GroupMember).where(GroupMember.person_id == person.id)
    ).all():
        quit_group(session, member)
    drop_access(session, select(App.id).where(App.owner_id == person.id))
    person.issuer = person.subject = person.email = None
    person.rights = "[]"
    person.apps_last_used_at = None
    return forgotten


def _check_free(session: Session, login: str) -> None:
    """Raise, as `person_for` says, for a login that a new person may not have."""
    refusal = login_problem(login)
    if refusal is not None:
        raise LoginRefused(refusal)
    holder = _person_row(session, login)
    if holder is not None and holder.deleted_at is not None:
        raise AccountDeleted(str(_taken(login)))
    if holder is not None:
        raise _taken(login)
    if name_taken(session, login):
        raise _taken_by_group(login)


def _taken(login: str) -> LoginTaken:
    """What a person reads of a login that someone has, or had."""
    return LoginTaken(f"Someone already has the login {login!r}. Choose another one.")


def _taken_by_group(login: str) -> LoginTaken:
    """Why a login a group has as its name is refused, and what to do."""
    return LoginTaken(f"A group is named {login!r}, and no login may be: choose another one.")
