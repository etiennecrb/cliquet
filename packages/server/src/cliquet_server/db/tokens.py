"""API tokens: whose each is, what it is limited to, which token made it, and when it
expires."""

from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cliquet_server import tokens as api_tokens

from .access import holds
from .infos import PersonInfo, TokenInfo, TokenLimit
from .refusals import MakerExpiring, TokenExpired
from .rows import Records, app_row, aware, hold, membership_of, person_info
from .tables import LIVE, App, Group, Person, Token, TokenApp


class TokenRecords(Records):
    """The API tokens of each person."""

    def create_token(
        self,
        person_id: int,
        name: str,
        now: datetime,
        limits: Sequence[TokenLimit] | None = None,
        made_by: str | None = None,
        days: int | None = api_tokens.DEFAULT_DAYS,
        *,
        group: str | None = None,
    ) -> tuple[TokenInfo, str]:
        """Make a named token for a person, and return it with the token itself, which is
        never kept. With `limits`, it works only on those apps' endpoints, each as its role:
        one the person holds, or any for the app's owner, whose roles the caller checks
        against the app. With `group`, one the person accepted, instead of limits, it holds
        only the roles that group gives them, and goes when they leave it. It works for
        `days`, one of `LIFETIMES`, or for good with None.

        With `made_by`, the public id of the person's token that makes it, it names that
        token, goes when that one is revoked, and never outlives it: `days` None is then the
        default lifetime, cut to end with its maker's.

        Raises `ValueError` for a name that isn't one, one already used, no limit, two for
        one app, a limit the person may not have, a lifetime that isn't one, or a token made
        by a token that is gone, is limited, expires too soon, would make one for everywhere
        or one that outlives it: `MakerExpiring` when it expires within the shortest
        lifetime. Raises `ValueError` too for both limits and a group, and a group they aren't
        a member of."""
        info, token, _ = self._create_token(person_id, name, now, limits, made_by, days, group)
        return info, token

    def replace_embedded_token(
        self,
        person_id: int,
        name: str,
        now: datetime,
        limits: Sequence[TokenLimit] | None,
        days: int | None,
        *,
        group: str | None = None,
    ) -> tuple[TokenInfo, str, list[tuple[str, str]]]:
        """Make the embedding app's token for a person, `name` being its whole name, `embed:
        …`, as `create_token` makes one, limited to `limits` or to `group`, and return it with
        the token itself and the tokens it replaced, each by its public id and name. In the
        same transaction, the person's token of the same name, if any, is revoked first, with
        the tokens it made, as `revoke_token` does: a token never outlives its maker. They are
        given in that order, or none. Raises `ValueError` as `create_token` does, and then
        revokes nothing."""
        return self._create_token(person_id, name, now, limits, None, days, group, embedded=True)

    def _create_token(
        self,
        person_id: int,
        name: str,
        now: datetime,
        limits: Sequence[TokenLimit] | None,
        made_by: str | None,
        days: int | None,
        group: str | None = None,
        *,
        embedded: bool = False,
    ) -> tuple[TokenInfo, str, list[tuple[str, str]]]:
        """Make a token, as `create_token` says, or with `embedded`, the embedding app's, as
        `replace_embedded_token` says."""
        aware(now)
        _check_wanted(limits, group, made_by, days)
        token = api_tokens.new_token()
        with self._sessions.begin() as session:
            # So that the tokens counted are all there are.
            hold(session, Person, person_id)
            # In the same transaction as the new token: one made while its maker is revoked
            # never outlives it.
            parent = _maker(session, person_id, made_by, now) if made_by is not None else None
            expires_at = _expires_at(now, days, parent)
            replaced = _revoke_embedded(session, person_id, name) if embedded else []
            name, limits, apps = _new_token(session, person_id, name, limits, now, embedded)
            group_id = None if group is None else _token_group(session, person_id, group)
            row = Token(
                person_id=person_id,
                name=name,
                hash=api_tokens.digest(token),
                public_id=api_tokens.new_id(),
                created_at=now,
                limited=limits is not None or group is not None,
                made_by=parent.id if parent is not None else None,
                expires_at=expires_at,
                group_id=group_id,
            )
            session.add(row)
            try:
                session.flush()
            except IntegrityError:
                # The same name, made by another request at the same moment.
                raise ValueError(
                    f"You already have a token named {name!r}: choose another name."
                ) from None
            for app, limit in apps:
                session.add(TokenApp(token_id=row.id, app_id=app.id, role=limit.role))
            maker = parent.name if parent is not None else None
            if group is not None:
                limits = ()
            return _token_info(row, limits, maker, group), token, replaced

    def check_token(
        self,
        person_id: int,
        name: str,
        limits: Sequence[TokenLimit],
        now: datetime,
        *,
        group: str | None = None,
    ) -> str:
        """Check a limited token, to `limits` or, with none, to `group`, as `create_token`
        would, without making it, and return its name, trimmed. Raises `ValueError` as
        `create_token` does."""
        aware(now)
        with self._sessions.begin() as session:
            if group is not None:
                _token_group(session, person_id, group)
            checked = None if group is not None else limits
            return _new_token(session, person_id, name, checked, now)[0]

    def tokens(self, person_id: int) -> list[TokenInfo]:
        """A person's tokens, newest first, each with the name of the token that made it."""
        with self._sessions.begin() as session:
            rows = session.execute(
                select(Token, Group.name)
                .outerjoin(Group, Group.id == Token.group_id)
                .where(Token.person_id == person_id)
                .order_by(Token.created_at.desc(), Token.id.desc())
            ).all()
            limits = _limits_of(session, [row.id for row, _ in rows if row.limited])
            # A token's maker is the same person's: it is in this list.
            names = {row.id: row.name for row, _ in rows}
            return [
                _token_info(
                    row,
                    limits.get(row.id, ()) if row.limited else None,
                    names.get(row.made_by),
                    group,
                )
                for row, group in rows
            ]

    def find_token(self, person_id: int, public_id: str) -> tuple[int, str] | None:
        """The id and name of the person's token with this public id, if they have one."""
        with self._sessions.begin() as session:
            found = session.execute(
                select(Token.id, Token.name).where(
                    Token.person_id == person_id, Token.public_id == public_id
                )
            ).one_or_none()
            return None if found is None else (found[0], found[1])

    def revoke_token(self, person_id: int, token_id: int) -> list[str] | None:
        """Revoke one of a person's tokens, and the tokens it made, at once, and give the names
        of those it made: None when there was no such token."""
        with self._sessions.begin() as session:
            # Before reading the tokens it made, as making one holds its person first: one made
            # meanwhile goes too.
            hold(session, Person, person_id)
            row = session.get(Token, token_id)
            if row is None or row.person_id != person_id:
                return None
            return [name for _, name in revoke(session, row)[1:]]

    def token_access(
        self, token: str, now: datetime
    ) -> tuple[PersonInfo, tuple[TokenLimit, ...] | None, api_tokens.ApiToken] | None:
        """The person a token acts as, the apps and roles it is limited to, None for
        everywhere, and its name, id and group, or None when it is no token of theirs. A token
        limited to a group has no apps, `()`, and its group's name in `ApiToken.group`: it
        reaches only what that group gives. A limited token with neither, whose apps are all
        gone, is no token. Its last use is kept to the minute. Raises `TokenExpired` for one
        that expired, whose use isn't kept."""
        aware(now)
        if not api_tokens.is_token(token):
            return None
        wanted = api_tokens.digest(token)
        with self._sessions.begin() as session:
            found = session.execute(
                select(Token, Person, Group.name)
                .join(Person, Token.person_id == Person.id)
                .outerjoin(Group, Group.id == Token.group_id)
                .where(Token.hash == wanted, LIVE)
            ).one_or_none()
            if found is None:
                return None
            row, person, group = found
            limits = _limits_of(session, [row.id]).get(row.id, ()) if row.limited else None
            named = api_tokens.ApiToken(row.name, row.public_id, row.limited, group)
            if api_tokens.expired(row.expires_at, now):
                assert row.expires_at is not None
                raise TokenExpired(person_info(person), limits, named, row.expires_at)
            if limits == () and group is None:
                # A limited token whose apps are all gone works nowhere, never everywhere.
                return None
            last = row.last_used_at
            if last is None or (now - last).total_seconds() >= 60:
                if not hold(session, Token, row.id):
                    # Revoked since it was read.
                    return None
                row.last_used_at = now
            return person_info(person), limits, named


def _token_info(
    row: Token,
    limits: tuple[TokenLimit, ...] | None,
    made_by: str | None,
    group: str | None = None,
) -> TokenInfo:
    """What is told of a token: `limits` are its own, `made_by` the name of the token that made
    it, and `group` the one it is limited to."""
    return TokenInfo(
        id=row.id,
        name=row.name,
        created_at=row.created_at,
        last_used_at=row.last_used_at,
        limits=limits,
        public_id=row.public_id,
        made_by=made_by,
        expires_at=row.expires_at,
        group=group,
    )


def _token_group(session: Session, person_id: int, name: str) -> int:
    """The id of the group a new token is limited to, once its person accepted it. Raises
    `ValueError`."""
    member = membership_of(session, person_id, name)
    if member is None or member.accepted_at is None:
        raise ValueError(
            f"You aren't a member of a group named {name}: limit the token to one of yours."
        )
    return member.group_id


def _maker(session: Session, person_id: int, public_id: str, now: datetime) -> Token:
    """The person's token, by its public id, that makes another. Raises `ValueError` when it
    is gone, revoked meanwhile, expired meanwhile, or limited, as a limited token makes
    none."""
    row = session.scalar(
        select(Token).where(Token.person_id == person_id, Token.public_id == public_id)
    )
    if row is None:
        raise ValueError("The token you are using was revoked: it makes no token any more.")
    if api_tokens.expired(row.expires_at, now):
        raise ValueError("The token you are using expired: it makes no token any more.")
    if row.limited:
        raise ValueError(
            "A token limited to apps makes no token: use a token for everywhere, or sign in."
        )
    return row


def revoke(session: Session, row: Token) -> list[tuple[str, str]]:
    """Revoke a token and the tokens it made, and give the public id and name of each, that
    one first, then those it made, oldest first."""
    # One level deep: a token made by a token is limited, and a limited token makes none, as
    # `create_token` refuses, so the tokens it made made none in turn.
    made = session.execute(
        select(Token.id, Token.public_id, Token.name)
        .where(Token.person_id == row.person_id, Token.made_by == row.id)
        .order_by(Token.id)
    ).all()
    gone = [(row.public_id, row.name), *((one.public_id, one.name) for one in made)]
    ids = [*(one.id for one in made), row.id]
    session.execute(delete(TokenApp).where(TokenApp.token_id.in_(ids)))
    session.execute(delete(Token).where(Token.id.in_(ids)))
    return gone


def _expires_at(now: datetime, days: int | None, maker: Token | None) -> datetime | None:
    """When a new token made at `now` for `days` expires: never for None, unless a token
    makes it. Then it never outlives its maker: None is the default lifetime, cut to end with
    the maker's, and a lifetime past the maker's is refused. Raises `ValueError`, and
    `MakerExpiring` for a maker that expires within the shortest lifetime."""
    if maker is None:
        return None if days is None else now + timedelta(days=days)
    latest = maker.expires_at
    if latest is not None and latest - now < timedelta(days=api_tokens.LIFETIMES[0]):
        raise MakerExpiring(latest)
    wanted = now + timedelta(days=api_tokens.DEFAULT_DAYS if days is None else days)
    if latest is None or wanted <= latest:
        return wanted
    if days is None:
        return latest
    raise ValueError(
        f"The token you call with expires on {api_tokens.expiry(latest)}, and a token it "
        "makes never outlives it: choose fewer days, or leave days out to end with it."
    )


def _limits_of(session: Session, token_ids: list[int]) -> dict[int, tuple[TokenLimit, ...]]:
    """The apps and roles each of these tokens is limited to, in the order of the apps' names.
    A token with none is left out."""
    rows = session.execute(
        select(TokenApp.token_id, TokenApp.role, App.name, Person.login)
        .join(App, TokenApp.app_id == App.id)
        .join(Person, App.owner_id == Person.id)
        .where(TokenApp.token_id.in_(token_ids))
    )
    found: dict[int, list[TokenLimit]] = {}
    for token_id, role, name, login in rows:
        found.setdefault(token_id, []).append(TokenLimit(login, name, role))
    return {token_id: tuple(sorted(limits, key=_by_app)) for token_id, limits in found.items()}


def _by_app(limit: TokenLimit) -> tuple[str, str]:
    """A limit's place among a token's: by its app's owner then name, the same in Python
    whatever the database's collation."""
    return limit.login, limit.name


def _check_wanted(
    limits: Sequence[TokenLimit] | None, group: str | None, made_by: str | None, days: int | None
) -> None:
    """Raise `ValueError` for a token nobody may make, as `create_token` says, whoever asks."""
    if group is not None and limits is not None:
        raise ValueError(
            "A token is limited to apps or to a group, never both: choose one of them."
        )
    if limits is None and group is None and made_by is not None:
        raise ValueError(
            "A token made with a token works only for the apps you choose: limit it to them."
        )
    if days is not None and days not in api_tokens.LIFETIMES:
        raise ValueError(f"A token works for {api_tokens.lifetimes()}: choose one.")


def _revoke_embedded(session: Session, person_id: int, name: str) -> list[tuple[str, str]]:
    """Revoke the person's token of this name that the embedding app made, if any, as `revoke`
    does, and give what it revoked."""
    named = api_tokens.token_name(name, embedded=True)
    same = session.scalar(select(Token).where(Token.person_id == person_id, Token.name == named))
    return revoke(session, same) if same is not None else []


def _new_token(
    session: Session,
    person_id: int,
    name: str,
    limits: Sequence[TokenLimit] | None,
    now: datetime,
    embedded: bool = False,
) -> tuple[str, tuple[TokenLimit, ...] | None, list[tuple[App, TokenLimit]]]:
    """A new token of the person's: its name, trimmed, its limits, in the order of their
    apps' names, and the app of each. Raises `ValueError` for a name that isn't one, as
    `token_name` says with `embedded`, or that the person already gave a token, expired or
    not, when they have the most tokens there may be, expired ones included, or for limits
    they may not have."""
    name = api_tokens.token_name(name, embedded=embedded)
    ordered = _checked_limits(limits) if limits is not None else None
    person = session.get(Person, person_id)
    if person is None:
        raise ValueError("there is no such person")
    apps = [(_limit_app(session, person, one), one) for one in ordered or ()]
    mine = session.scalars(select(Token).where(Token.person_id == person_id)).all()
    same = next((one for one in mine if one.name == name), None)
    if same is not None and api_tokens.expired(same.expires_at, now):
        raise ValueError(
            f"Your token named {name!r} expired: revoke it first to use its name again, or "
            "choose another name."
        )
    if same is not None:
        raise ValueError(f"You already have a token named {name!r}: choose another name.")
    if len(mine) >= api_tokens.MAX_TOKENS:
        raise ValueError(
            f"You have {api_tokens.MAX_TOKENS} tokens, the most there may be. "
            "Revoke one you no longer use first."
        )
    return name, ordered, apps


def _checked_limits(limits: Sequence[TokenLimit]) -> tuple[TokenLimit, ...]:
    """A new token's limits, in the order of their apps' names. Raises `ValueError` when there
    are none, or two for one app."""
    ordered = tuple(sorted(limits, key=_by_app))
    if not ordered:
        raise ValueError("A limited token works for at least one app: choose one.")
    apps = [(one.login, one.name) for one in ordered]
    if len(set(apps)) != len(apps):
        raise ValueError("A token holds one role in each app it works for: choose one per app.")
    return ordered


def _limit_app(session: Session, person: Person, limit: TokenLimit) -> App:
    """The app a new token is limited to, once the person may use it as the limit's role.
    Raises `ValueError`."""
    app = app_row(session, limit.login, limit.name)
    if app is None or app.published_at is None:
        raise ValueError(f"There is no app {limit.login}/{limit.name} to limit a token to.")
    if app.owner_id != person.id and not holds(session, person.id, app.id, limit.role):
        raise ValueError(
            f"You don't hold the role {limit.role} in {limit.login}/{limit.name}: "
            "choose one of your roles."
        )
    return app
