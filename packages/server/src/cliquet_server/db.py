"""The server's database: which apps exist, who owns them, and where their sandbox is.

The models stay inside this module. Every method returns plain frozen dataclasses, so
nothing outside holds a database session.
"""

import json
import re
import secrets
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    cast,
    create_engine,
    delete,
    func,
    null,
    or_,
    select,
    text,
    union_all,
    update,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import (
    DeclarativeBase,
    InstrumentedAttribute,
    Mapped,
    Session,
    aliased,
    mapped_column,
    relationship,
    sessionmaker,
)
from sqlalchemy.sql import Subquery
from sqlalchemy.types import TypeDecorator

from cliquet.manifest import MAX_TITLE, title_problem
from cliquet.tools import MAX_APP_NAME

from . import tokens as api_tokens
from .identity import is_email, login_problem
from .manifest import ACCENT
from .migrations import migrate

# As long as the SDK lets an app be named: its tools' full names must fit an MCP client.
APP_NAME = re.compile(rf"^[a-z][a-z0-9_-]{{0,{MAX_APP_NAME - 1}}}$")
LOGIN = re.compile(r"^[a-z0-9][a-z0-9-]{0,38}$")
# The errors of an app's code kept for its owner: how many for each app, for how long, and
# how many bytes of each one's text. So an app that fails every minute can't fill the volume.
ERRORS_KEPT = 200
ERRORS_KEPT_FOR = timedelta(days=30)
MAX_ERROR_TEXT = 16 * 1024
# How many characters of each error's text a list reads: enough for what failed.
ERROR_START = 1000
# How many of an app's errors may be failed starts, so an outage whose text changes at each
# try can't push its calls' errors out, and for how long a start that fails the same way is
# the same failure: a failed start is tried again each minute while requests come.
STARTS_KEPT = 20
SAME_START_FOR = timedelta(days=1)
# How many times an owner is assigned again when another process took their seat meanwhile.
SEAT_TRIES = 5
# The identity of an account the app Cliquet is embedded in makes: this issuer, and this
# prefix and the login as its subject, as the development login's is `cliquet://dev`.
EMBED_ISSUER = "cliquet://embed"
EMBED_SUBJECT = "embed:"
# The webhooks one app may have, and the longest address one may call.
MAX_WEBHOOKS = 10
MAX_WEBHOOK_URL = 2000
# The longest status a webhook keeps of its last call, such as `200` or `timeout`.
MAX_WEBHOOK_STATUS = 200
# The most people a group may hold, those invited and waiting included, and the most groups a
# person may be in, as a member or a manager, accepted or waiting.
MAX_GROUP_MEMBERS = 100
MAX_GROUPS = 20


class LoginRefused(ValueError):
    """A login that breaks the rules a chosen one follows."""


class LoginTaken(LoginRefused):
    """Someone already has this login."""


class AccountDeleted(LoginTaken):
    """This login's account was deleted: the login is kept, and nobody may use it again."""


class EmailTaken(ValueError):
    """Another person already has the email the sign-in provider verified, so this identity
    can't take it."""


class AppExists(Exception):
    """This owner already has an app of this name."""


class GroupRefused(ValueError):
    """A change to a group that isn't allowed, in a sentence that says why and what to do."""


class _Raced(Exception):
    """Another request made or removed what this one had looked for: it starts again."""


class UtcDateTime(TypeDecorator[datetime]):
    """A time kept in UTC. SQLite drops the offset, so it is put back on the way out."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("a time needs its offset")
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True)
class AppInfo:
    login: str
    name: str
    description: str
    created_at: datetime
    published_at: datetime | None
    # The app's accent and icon from its manifest at publish: an accent is `#rrggbb`, or None
    # for Cliquet's own colour, and an icon one of Lucide's names, or None for the letter.
    accent: str | None
    icon: str | None
    # The app's name as people read it, from its manifest at publish, or None for its name.
    title: str | None


@dataclass(frozen=True)
class SandboxInfo:
    """An owner's sandbox, as an executor that gives each owner one of their own keeps it."""

    login: str
    name: str
    url: str
    token: str
    sdk: str
    ready_at: datetime | None


@dataclass(frozen=True)
class Shard:
    """A sandbox with the owners assigned to it, as an executor whose owners may share one
    keeps it: a Fly Sprite. `url` and `sdk` are empty, and `ready_at` None, until it is set
    up."""

    id: int
    name: str
    url: str
    token: str
    sdk: str
    ready_at: datetime | None
    # Whether it was made for several owners: its name is then no owner's.
    shared: bool
    # When `cliquet-server forget-sandbox` asked for it to be set up again, until it is.
    forgotten_at: datetime | None
    # Each owner's ID and login, by ID: the ID names them to the sandbox.
    owners: tuple[tuple[int, str], ...]

    @property
    def logins(self) -> tuple[str, ...]:
        """The logins of the owners assigned to it, by their ID."""
        return tuple(login for _, login in self.owners)

    def owner_id(self, login: str) -> int | None:
        """The ID of the owner with this login, or None when they aren't assigned to it."""
        return next((one for one, name in self.owners if name == login), None)


class Right(StrEnum):
    """What Cliquet lets a person do across the server, as opposed to an app's roles, which
    decide what they may do inside one app."""

    BUILD = "build"
    # A larger monthly sandbox budget: see `sandbox_time`.
    PLUS = "plus"


@dataclass(frozen=True)
class PersonInfo:
    id: int
    issuer: str | None
    subject: str | None
    email: str | None
    login: str
    created_at: datetime
    rights: frozenset[Right]
    # Whether the sign-in provider verified the person's email: until then they have no email,
    # and claim nothing by one. Once verified, they keep no email when another account has it.
    email_verified: bool
    # When the account was deleted: its login is kept, and nothing else of it.
    deleted_at: datetime | None = None


@dataclass(frozen=True)
class Forgotten:
    """What deleting an account forgot of the person's identity, so the operator can delete
    them at the sign-in provider too: its issuer and subject, and their email. Each is None
    when there was none, or when an earlier run of the deletion forgot it already."""

    issuer: str | None
    subject: str | None
    email: str | None


def may(person: PersonInfo, right: Right) -> bool:
    """Whether Cliquet grants this person the right: the one check every gate makes."""
    return right in person.rights


@dataclass(frozen=True)
class MembershipInfo:
    person: PersonInfo
    app: AppInfo
    role: str
    created_at: datetime


@dataclass(frozen=True)
class HeldRole:
    """One role a person holds in an app, as `Database.roles` reads it, and where it comes
    from: their own membership, `own`, and the groups they accepted that it is shared with, by
    name. Each gives it alone, and taking one back leaves the others. The owner holds every
    role, which only the app knows."""

    app: AppInfo
    role: str
    own: bool
    groups: tuple[str, ...]


@dataclass(frozen=True)
class GroupMemberInfo:
    """A person who accepted a group, as its members see them: their login, whether they
    manage it, and since when they are in it."""

    login: str
    manager: bool
    since: datetime


@dataclass(frozen=True)
class WaitingMember:
    """Someone a manager invited to a group, by the email the manager typed, who hasn't
    accepted yet: whether that email has an account is never told, as with a share."""

    email: str
    since: datetime


@dataclass(frozen=True)
class GroupShareInfo:
    """An app shared with a group, by its owner and name, under one role."""

    login: str
    name: str
    role: str
    created_at: datetime


@dataclass(frozen=True)
class GroupInfo:
    """A group: its name, the login of the person who made it, None for one the embedding app
    made, which has no managers, its members who accepted it, those invited who haven't yet,
    and the apps shared with it. Its members see the rest; only its managers see `waiting`."""

    name: str
    made_by: str | None
    created_at: datetime
    members: tuple[GroupMemberInfo, ...]
    waiting: tuple[WaitingMember, ...]
    shares: tuple[GroupShareInfo, ...]


@dataclass(frozen=True)
class PersonGroup:
    """A group a person is in, as they see it: whether they manage it, whether they accepted
    it, and since when, the day they accepted it or were invited."""

    name: str
    manager: bool
    accepted: bool
    since: datetime


# What sharing a role did: shared it with the email, whether that made a share to accept, an
# invitation or nothing new, or nothing, for the owner's own email.
type Shared = Literal["shared", "owner"]


@dataclass(frozen=True)
class PendingShare:
    """A share its person hasn't accepted yet: only what Cliquet knows itself, never what the
    app's author wrote, such as its description."""

    login: str
    name: str
    role: str
    created_at: datetime


@dataclass(frozen=True)
class WaitingShare:
    """A share of an app that its person hasn't accepted yet: the email the owner shared it
    with, the only thing the owner may see of it, and the person it waits for."""

    email: str
    person: PersonInfo
    role: str
    created_at: datetime


@dataclass(frozen=True)
class TokenLimit:
    """One app a limited token works for, and its one role there. `-` is an app without
    roles."""

    login: str
    name: str
    role: str


@dataclass(frozen=True)
class TokenInfo:
    """An API token, as its person sees it in the list: never the token itself. A token
    without limits works everywhere its person may go; one with limits only for their apps,
    one role in each, in the order of their names; and one limited to a group, with none, only
    for the apps shared with it, with the roles it gives."""

    id: int
    name: str
    created_at: datetime
    last_used_at: datetime | None
    limits: tuple[TokenLimit, ...] | None
    # The id the apps it reaches see, never the token itself.
    public_id: str
    # The name of the token that made it, if a token did.
    made_by: str | None
    # When it stops working: None for one that never does.
    expires_at: datetime | None
    # The group it is limited to, if it is: then it has no limits of its own, `()`.
    group: str | None = None

    def expired(self, now: datetime) -> bool:
        """Whether it no longer works, at `now`."""
        return self.expires_at is not None and self.expires_at <= now


class TokenExpired(Exception):
    """A token that expired `at`: it acts as nobody. What it would give, its person, its
    limits and its name and id, tells the owner of an app it is limited to that an agent
    still uses it."""

    def __init__(
        self,
        person: PersonInfo,
        limits: tuple[TokenLimit, ...] | None,
        token: api_tokens.ApiToken,
        at: datetime,
    ) -> None:
        super().__init__(f"the token {token.name!r} expired")
        self.person, self.limits, self.token, self.at = person, limits, token, at


class MakerExpiring(ValueError):
    """The token that would make a token expires `at`, sooner than the shortest lifetime:
    `app_auth.maker_expiring` says it, with where to make another."""

    def __init__(self, at: datetime) -> None:
        super().__init__(f"the token expires on {api_tokens.expiry(at)}")
        self.at = at


@dataclass(frozen=True)
class InvitationInfo:
    app: AppInfo
    email: str
    role: str
    created_at: datetime


@dataclass(frozen=True)
class ErrorInfo:
    """An error of an app's code, as the app's owner reads it: its id, when it happened, who
    called which tool with which role, None in an app without roles, and its text with its
    traceback, or the start of it in a list. Never the call's arguments.

    An app's failed start has no caller, role or tool: nobody's call was made.
    """

    id: str
    at: datetime
    caller: str | None
    role: str | None
    tool: str | None
    text: str

    @property
    def start(self) -> bool:
        """Whether it is the app's failed start, rather than a call its code failed."""
        return self.tool is None


@dataclass(frozen=True)
class WebhookInfo:
    """A webhook: the runner's address Cliquet calls when one role of an app has work, as its
    owner reads it. Never its secret, which `webhooks.webhook_secret` derives from `id` and
    `generation` each time it is needed."""

    # Public, such as `wh_` and 16 hex digits.
    id: str
    login: str
    app: str
    # The role whose work it calls about: None in an app without roles.
    role: str | None
    url: str
    generation: int
    # The name of the token that made it, or None when its owner made it without one.
    made_by: str | None
    created_at: datetime
    # Its last call, as `Database.record_webhook_call` keeps it: when it went, its short status,
    # such as `200`, `timeout` or `refused: private address`, and since when its calls fail,
    # None while the last one went through.
    last_called_at: datetime | None
    last_status: str | None
    failing_since: datetime | None


class Base(DeclarativeBase):
    pass


class _Person(Base):
    __tablename__ = "people"
    __table_args__ = (UniqueConstraint("issuer", "subject"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    issuer: Mapped[str | None] = mapped_column(String(500), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(500), nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True, nullable=True)
    login: Mapped[str] = mapped_column(String(39), unique=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    # The names of the rights Cliquet grants the person, a sorted JSON list.
    rights: Mapped[str] = mapped_column(Text, default="[]")
    # Whether the sign-in provider verified their email, as `PersonInfo` says. A person the
    # operator makes is vouched for, and claimed only by a verified email.
    email_verified: Mapped[bool] = mapped_column(Boolean, default=True)
    # When their apps or the builder were last used, to warm their sandbox at boot.
    apps_last_used_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # When their account was deleted. The row stays, so the login is reserved for ever and the
    # id, which a session holds, is never given to anyone else.
    deleted_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)


class _App(Base):
    __tablename__ = "apps"
    __table_args__ = (UniqueConstraint("owner_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    name: Mapped[str] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    published_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # The group whose token started it as a draft, if one did: what that token may build.
    made_for_group_id: Mapped[int | None] = mapped_column(
        ForeignKey("groups.id", name="apps_made_for_group_id_fkey"), nullable=True
    )
    look: Mapped[_AppLook | None] = relationship(lazy="joined", cascade="all, delete-orphan")
    titled: Mapped[_AppTitle | None] = relationship(lazy="joined", cascade="all, delete-orphan")


class _AppLook(Base):
    """How an app's tile looks, from its manifest at publish. An app published before it was
    kept has no row, and gets one when it next starts."""

    __tablename__ = "app_looks"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    accent: Mapped[str | None] = mapped_column(String(7))
    icon: Mapped[str | None] = mapped_column(String(64))


class _AppTitle(Base):
    """An app's name as people read it, from its manifest at publish. An app without a row
    reads as its name."""

    __tablename__ = "app_titles"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    title: Mapped[str] = mapped_column(String(MAX_TITLE))


class _Sandbox(Base):
    """A sandbox: an owner's own container, or a Fly Sprite that one owner or several are
    assigned to. `sandbox_owners` says whose it is."""

    __tablename__ = "sandboxes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    url: Mapped[str] = mapped_column(String(500))
    token: Mapped[str] = mapped_column(String(500))
    sdk: Mapped[str] = mapped_column(String(64))
    ready_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # Whether it was made for several owners, as `Shard` says.
    shared: Mapped[bool] = mapped_column(Boolean, default=False)
    # When it was asked to be set up again, as `Shard` says.
    forgotten_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)


class _SandboxOwner(Base):
    """The sandbox each owner is assigned to: one each, which several owners may share, each
    in a seat of their own. A sandbox has as many seats as owners may share it, so that two
    processes that assign owners at once never fill one beyond that."""

    __tablename__ = "sandbox_owners"
    # Also how a sandbox's owners are found.
    __table_args__ = (UniqueConstraint("sandbox_id", "seat"),)

    owner_id: Mapped[int] = mapped_column(ForeignKey("people.id"), primary_key=True)
    sandbox_id: Mapped[int] = mapped_column(ForeignKey("sandboxes.id"))
    seat: Mapped[int] = mapped_column(Integer)


class _Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("person_id", "app_id", "role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"))
    role: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class _Share(Base):
    """A role shared with a known person, waiting for them to accept it. It gives no access
    until it becomes a membership."""

    __tablename__ = "shares"
    __table_args__ = (UniqueConstraint("person_id", "app_id", "role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"))
    role: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    # The email the owner shared it with, which the person's own may no longer be.
    email: Mapped[str] = mapped_column(String(320))


class _Token(Base):
    """An API token: it acts as its person. Only its hash is kept. A limited one works only
    for the apps of its limits: with none left, it works nowhere."""

    __tablename__ = "tokens"
    __table_args__ = (UniqueConstraint("person_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    name: Mapped[str] = mapped_column(String(api_tokens.MAX_NAME))
    hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    last_used_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    limited: Mapped[bool] = mapped_column(Boolean, default=False)
    # What the apps it reaches see of it: random, so it tells nothing of the other tokens.
    public_id: Mapped[str] = mapped_column(String(20), unique=True)
    # The token that made this one, if a token did, not the console or a sign-in: this one
    # goes when that one is revoked.
    made_by: Mapped[int | None] = mapped_column(ForeignKey("tokens.id", name="tokens_made_by_fkey"))
    # When it stops working: None for one its person made to never expire, and for every
    # token made before tokens expired.
    expires_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # The group a limited token is limited to, if it is, instead of apps: it holds the roles
    # the group gives, never its person's own, and goes when they leave the group.
    group_id: Mapped[int | None] = mapped_column(
        ForeignKey("groups.id", name="tokens_group_id_fkey"), nullable=True
    )


class _TokenLimit(Base):
    """One app a limited token works for, and its one role there."""

    __tablename__ = "token_limits"

    token_id: Mapped[int] = mapped_column(ForeignKey("tokens.id"), primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(40))


class _AppRoles(Base):
    """The roles an app's live version declares, in its order, as kept before its whole manifest
    was: read only, for an app not published or started since."""

    __tablename__ = "app_roles"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    roles: Mapped[str] = mapped_column(Text)


class _AppManifest(Base):
    """The whole manifest of an app's live version, as JSON, kept at each publish and start: so
    the builder says what a new version changes with the live one not running."""

    __tablename__ = "app_manifests"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    manifest: Mapped[str] = mapped_column(Text)


class _Invitation(Base):
    __tablename__ = "invitations"
    __table_args__ = (UniqueConstraint("app_id", "email", "role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"))
    email: Mapped[str] = mapped_column(String(320))
    role: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class _Group(Base):
    """A group of people: an app shared with it reaches each member who accepted it, now and
    later. Its name shares the logins' namespace. One the embedding app made has no maker and
    no managers: it manages it alone."""

    __tablename__ = "groups"
    __table_args__ = (UniqueConstraint("name", name="groups_name_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(39))
    made_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("people.id", name="groups_made_by_id_fkey"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class _GroupMember(Base):
    """A person in a group. Until they accept it, they wait, and reach nothing through it."""

    __tablename__ = "group_members"
    __table_args__ = (
        UniqueConstraint("group_id", "person_id", name="group_members_group_id_person_id_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", name="group_members_group_id_fkey")
    )
    person_id: Mapped[int] = mapped_column(
        ForeignKey("people.id", name="group_members_person_id_fkey")
    )
    manager: Mapped[bool] = mapped_column(Boolean, default=False)
    accepted_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    # The email a manager invited them with, which the group shows of them until they accept,
    # as an invitation's: None for someone added by login.
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    invited_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("people.id", name="group_members_invited_by_id_fkey"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class _GroupInvitation(Base):
    """An email invited to a group that no account has yet: it becomes a member waiting to
    accept at the first sign-in with it."""

    __tablename__ = "group_invitations"
    __table_args__ = (
        UniqueConstraint("group_id", "email", name="group_invitations_group_id_email_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", name="group_invitations_group_id_fkey")
    )
    email: Mapped[str] = mapped_column(String(320))
    invited_by_id: Mapped[int] = mapped_column(
        ForeignKey("people.id", name="group_invitations_invited_by_id_fkey")
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class _GroupShare(Base):
    """A role of an app shared with a group: every member who accepted the group holds it."""

    __tablename__ = "group_shares"
    __table_args__ = (
        UniqueConstraint(
            "group_id", "app_id", "role", name="group_shares_group_id_app_id_role_key"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_id: Mapped[int] = mapped_column(
        ForeignKey("groups.id", name="group_shares_group_id_fkey")
    )
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id", name="group_shares_app_id_fkey"))
    role: Mapped[str] = mapped_column(String(40))
    shared_by_id: Mapped[int] = mapped_column(
        ForeignKey("people.id", name="group_shares_shared_by_id_fkey")
    )
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class _AppError(Base):
    """An error of an app's code, in a call to the published app or in its start, kept for
    the app's owner. Its text may hold the app's data, so only the owner reads it. A start
    has no caller and no tool."""

    __tablename__ = "app_errors"
    __table_args__ = (UniqueConstraint("app_id", "error_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"))
    error_id: Mapped[str] = mapped_column(String(40))
    at: Mapped[datetime] = mapped_column(UtcDateTime)
    caller: Mapped[str | None] = mapped_column(String(39), nullable=True)
    role: Mapped[str | None] = mapped_column(String(40), nullable=True)
    tool: Mapped[str | None] = mapped_column(String(100), nullable=True)
    text: Mapped[str] = mapped_column(Text)


class _SandboxTime(Base):
    """How long an owner's sandbox was busy in one calendar month, in UTC, in whole seconds:
    kept for this month and the one before, only while a budget is set. A deleted account's
    stays until it is that old, so the whole server's count never drops."""

    __tablename__ = "sandbox_time"
    __table_args__ = (PrimaryKeyConstraint("person_id", "month", name="sandbox_time_pkey"),)

    person_id: Mapped[int] = mapped_column(
        ForeignKey("people.id", name="sandbox_time_person_id_fkey")
    )
    # Such as 2026-11.
    month: Mapped[str] = mapped_column(String(7))
    seconds: Mapped[int] = mapped_column(Integer)


class _Webhook(Base):
    """A runner's address that Cliquet calls when one role of an app has work. Its secret is
    derived from the server's secret key, its public id and its generation, and kept nowhere."""

    __tablename__ = "webhooks"
    # One per address for each role. An app without roles has none, and a unique constraint
    # would let a null role repeat, so each case has its own index.
    __table_args__ = (
        Index(
            "webhooks_app_id_role_url_key",
            "app_id",
            "role",
            "url",
            unique=True,
            sqlite_where=text("role IS NOT NULL"),
            postgresql_where=text("role IS NOT NULL"),
        ),
        Index(
            "webhooks_app_id_url_key",
            "app_id",
            "url",
            unique=True,
            sqlite_where=text("role IS NULL"),
            postgresql_where=text("role IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    public_id: Mapped[str] = mapped_column(String(20), unique=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id", name="webhooks_app_id_fkey"))
    role: Mapped[str | None] = mapped_column(String(40), nullable=True)
    url: Mapped[str] = mapped_column(String(MAX_WEBHOOK_URL))
    # Which secret it has: a new generation would give it a new one.
    generation: Mapped[int] = mapped_column(Integer, default=1)
    made_by: Mapped[str | None] = mapped_column(String(api_tokens.MAX_NAME), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    last_called_at: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(MAX_WEBHOOK_STATUS), nullable=True)
    failing_since: Mapped[datetime | None] = mapped_column(UtcDateTime, nullable=True)


# The people whose account wasn't deleted: the only ones a lookup finds.
_LIVE = _Person.deleted_at.is_(None)

# An `ErrorInfo`'s fields before its text, in their order.
_ERROR_FIELDS = (
    _AppError.error_id,
    _AppError.at,
    _AppError.caller,
    _AppError.role,
    _AppError.tool,
)


def open_database(data_dir: Path, url: str) -> Database:
    """Make the data folder and open the server's database, migrated to the newest
    revision."""
    data_dir.mkdir(parents=True, exist_ok=True)
    return Database(url)


class Database:
    """Which apps exist, who owns them, and where each owner's sandbox is."""

    def __init__(self, url: str) -> None:
        """Open the database at `url`, migrated to the newest revision. Raises
        `migrations.DatabaseRefused` for one this server can't migrate."""
        migrate(url)
        self._engine = create_engine(url)
        self._sessions = sessionmaker(self._engine, expire_on_commit=False)
        # This process assigns one owner at a time, so that owners asked for at once fill a
        # sandbox before another is made. Seats keep another process from overfilling it.
        self._assigning = threading.Lock()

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
        _aware(now)
        if not LOGIN.fullmatch(login):
            raise ValueError(
                f"a login is lower case letters, digits and hyphens: {login!r} is not one"
            )
        if not APP_NAME.fullmatch(name):
            raise ValueError(
                f"an app's name is at most {MAX_APP_NAME} lower case letters, digits, - or _, "
                f"starting with a letter: {name!r} is not one"
            )
        wanted = _email(email) if email is not None else None
        with self._sessions.begin() as session:
            owner = _person_for_login(session, login, now, wanted)
            # So that two requests that make the same app see each other.
            _hold(session, _Person, owner.id)
            found = session.scalar(select(_App).where(_App.owner_id == owner.id, _App.name == name))
            if found is not None:
                raise AppExists(f"{login} already has an app called {name}")
            group = None
            if made_for_group is not None:
                group = session.scalar(select(_Group.id).where(_Group.name == made_for_group))
            session.add(
                _App(
                    owner_id=owner.id,
                    name=name,
                    description="",
                    created_at=now,
                    made_for_group_id=group,
                )
            )
        return AppInfo(login, name, "", now, None, None, None, None)

    def app(self, login: str, name: str) -> AppInfo | None:
        """The app, or None when this owner has no such app."""
        with self._sessions.begin() as session:
            found = session.execute(
                select(_App, _Person.login)
                .join(_Person)
                .where(_Person.login == login, _App.name == name)
            ).one_or_none()
            return _info(*found) if found is not None else None

    def apps(self, login: str | None = None, *, published: bool = False) -> list[AppInfo]:
        """Every app, sorted by login then name; only one owner's, or only published ones."""
        query = select(_App, _Person.login).join(_Person).order_by(_Person.login, _App.name)
        if login is not None:
            query = query.where(_Person.login == login)
        if published:
            query = query.where(_App.published_at.is_not(None))
        with self._sessions.begin() as session:
            return [_info(row, owner) for row, owner in session.execute(query)]

    def keep_manifest(self, login: str, name: str, manifest: dict[str, Any]) -> None:
        """Keep the manifest of the app's live version, if there is such an app."""
        whole = json.dumps(manifest)
        for attempt in range(2):
            try:
                with self._sessions.begin() as session:
                    app = _app_row(session, login, name)
                    if app is None:
                        return
                    kept = session.get(_AppManifest, app.id)
                    if kept is None:
                        session.add(_AppManifest(app_id=app.id, manifest=whole))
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
        return self._kept(_AppRoles.roles, login, name)

    def kept_manifest(self, login: str, name: str) -> dict[str, Any] | None:
        """The manifest kept for the app, or None for one published before it was kept."""
        return self._kept(_AppManifest.manifest, login, name)

    def _kept(self, column: InstrumentedAttribute[str], login: str, name: str) -> Any:
        """The JSON kept in `column` for the app, or None if there is none."""
        with self._sessions.begin() as session:
            app = _app_row(session, login, name)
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
        """Keep the first publish time, this description, cut to 500 characters, and the
        look: the accent, which must be `#rrggbb` or None, the icon's name or None, and the
        app's name as people read it or None."""
        _aware(now)
        with self._sessions.begin() as session:
            row = _app_row(session, login, name)
            if row is None:
                raise ValueError(f"{login} has no app called {name}")
            if row.published_at is None:
                row.published_at = now
            row.description = description[:500]
            _set_look(row, accent, icon, title)

    def set_look(
        self, login: str, name: str, accent: str | None, icon: str | None, title: str | None
    ) -> None:
        """Keep the app's accent, which must be `#rrggbb` or None, its icon's name, and its
        name as people read it."""
        with self._sessions.begin() as session:
            row = _app_row(session, login, name)
            if row is None:
                raise ValueError(f"{login} has no app called {name}")
            _set_look(row, accent, icon, title)

    def delete_app(self, login: str, name: str) -> None:
        """Remove the app, if there is one."""
        with self._sessions.begin() as session:
            row = session.scalar(
                select(_App).join(_Person).where(_Person.login == login, _App.name == name)
            )
            if row is not None:
                # Before its shares and invitations, as a sign-in that claims one holds it, so
                # that the two take turns.
                _hold(session, _App, row.id)
                session.execute(delete(_Membership).where(_Membership.app_id == row.id))
                session.execute(delete(_Share).where(_Share.app_id == row.id))
                session.execute(delete(_Invitation).where(_Invitation.app_id == row.id))
                session.execute(delete(_GroupShare).where(_GroupShare.app_id == row.id))
                # A token limited to the app loses that limit, so it never reaches an app made
                # later with the same name. Limited still, it keeps its other apps, or none.
                session.execute(delete(_TokenLimit).where(_TokenLimit.app_id == row.id))
                session.execute(delete(_AppError).where(_AppError.app_id == row.id))
                session.execute(delete(_AppRoles).where(_AppRoles.app_id == row.id))
                session.execute(delete(_AppManifest).where(_AppManifest.app_id == row.id))
                session.execute(delete(_Webhook).where(_Webhook.app_id == row.id))
                session.delete(row)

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
        _aware(now)
        email = _email(email) if email is not None else None
        login = login.strip().lower()
        taken = LoginTaken(f"Someone already has the login {login!r}. Choose another one.")
        try:
            with self._sessions.begin() as session:
                person = _known_person(session, issuer, subject, email, now)
                if person is not None:
                    return _person_info(person)
                refusal = login_problem(login)
                if refusal is not None:
                    raise LoginRefused(refusal)
                holder = session.scalar(select(_Person).where(_Person.login == login))
                if holder is not None and holder.deleted_at is not None:
                    raise AccountDeleted(str(taken))
                if holder is not None:
                    raise taken
                if _name_taken(session, login):
                    raise _taken_by_group(login)
                # The first person a server ever has is the one who set it up: they may build,
                # with no command to run. A deleted account's row counts, so it happens once.
                first = session.scalar(select(_Person.id).limit(1)) is None
                person = _Person(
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
                return _person_info(person)
        except IntegrityError:
            # Another request made this person, or took this login, meanwhile.
            known = self.known_person(issuer, subject, email, now)
            if known is None:
                raise taken from None
            return known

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
        _aware(now)
        email = _email(email)
        subject = f"{EMBED_SUBJECT}{login}"
        for tried in range(2):
            try:
                with self._sessions.begin() as session:
                    holder = session.scalar(select(_Person).where(_Person.login == login))
                    if holder is not None:
                        _embeddable(holder, email, subject)
                    try:
                        person = _known_person(session, EMBED_ISSUER, subject, email, now)
                    except EmailTaken:
                        raise EmailTaken(
                            f"Another account already has the email {email!r}: give each "
                            "person their own."
                        ) from None
                    if person is None:
                        person = _person_for_login(session, login, now, email)
                        person.issuer, person.subject = EMBED_ISSUER, subject
                        person.email_verified = True
                    elif person.login != login:
                        # An account waiting for the email under another login: left as it was.
                        raise EmailTaken(
                            f"The account {person.login} already has the email {email!r}, and "
                            f"waits for it: make the account with the login {person.login} "
                            "to take it over."
                        )
                break
            except IntegrityError:
                # Another request made this account, or took its email, meanwhile: once more
                # finds it, or says why not.
                if tried:
                    raise
        right = self.grant if builds else self.withdraw
        return right(login, Right.BUILD), holder is None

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
        _aware(now)
        email = _email(email) if email is not None else None
        with self._sessions.begin() as session:
            person = _known_person(session, issuer, subject, email, now)
            return _person_info(person) if person is not None else None

    def had_people(self) -> bool:
        """Whether the server has ever had a person, a deleted account included: if not, the
        next one made may build."""
        with self._sessions.begin() as session:
            return session.scalar(select(_Person.id).limit(1)) is not None

    def person_by_login(self, login: str) -> PersonInfo | None:
        """The person with this login, if any and their account wasn't deleted."""
        with self._sessions.begin() as session:
            person = session.scalar(select(_Person).where(_Person.login == login, _LIVE))
            return _person_info(person) if person is not None else None

    def account(self, login: str) -> PersonInfo | None:
        """Whoever has or had this login, a deleted account too, or None when nobody did."""
        with self._sessions.begin() as session:
            person = session.scalar(select(_Person).where(_Person.login == login))
            return _person_info(person) if person is not None else None

    def deleted_logins(self) -> list[str]:
        """The logins of every deleted account, sorted."""
        with self._sessions.begin() as session:
            query = select(_Person.login).where(_Person.deleted_at.is_not(None))
            return list(session.scalars(query.order_by(_Person.login)))

    def deleted_logins_with_rows(self) -> list[str]:
        """The logins of the deleted accounts that still have an app, or a sandbox they are
        assigned to, which a stopped deletion left, sorted."""
        with self._sessions.begin() as session:
            app = select(_App.id).where(_App.owner_id == _Person.id).exists()
            sandbox = (
                select(_SandboxOwner.owner_id).where(_SandboxOwner.owner_id == _Person.id).exists()
            )
            query = select(_Person.login).where(_Person.deleted_at.is_not(None), or_(app, sandbox))
            return list(session.scalars(query.order_by(_Person.login)))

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
        _aware(now)
        with self._sessions.begin() as session:
            person = session.scalar(select(_Person).where(_Person.login == login))
            return _close(session, person, now) if person is not None else None

    def grant(self, login: str, right: Right) -> PersonInfo:
        """Grant the person with this login a right, kept until it is withdrawn."""
        return self._set_right(login, right, held=True)

    def withdraw(self, login: str, right: Right) -> PersonInfo:
        """Withdraw a right from the person with this login, if they hold it."""
        return self._set_right(login, right, held=False)

    def logins_with(self, right: Right) -> frozenset[str]:
        """The logins of the people who hold a right, deleted accounts left out."""
        with self._sessions.begin() as session:
            people = session.scalars(select(_Person).where(_LIVE))
            return frozenset(person.login for person in people if may(_person_info(person), right))

    def _set_right(self, login: str, right: Right, *, held: bool) -> PersonInfo:
        """Grant or withdraw a right. Raises ValueError when nobody has this login."""
        with self._sessions.begin() as session:
            person = session.scalar(select(_Person).where(_Person.login == login))
            if person is None:
                raise ValueError(
                    f"Nobody has the login {login!r} on this server: check it, or wait until "
                    "they have signed in and chosen it."
                )
            if person.deleted_at is not None:
                raise AccountDeleted(_deleted(login))
            if (right in _person_info(person).rights) is held:
                return _person_info(person)
            # So that a right granted or withdrawn meanwhile is kept.
            _hold(session, _Person, person.id)
            session.refresh(person)
            rights = _person_info(person).rights
            person.rights = json.dumps(sorted(rights | {right} if held else rights - {right}))
            return _person_info(person)

    def person_by_email(self, email: str) -> PersonInfo | None:
        """The person with this email, if any."""
        with self._sessions.begin() as session:
            wanted = _email(email)
            person = session.scalar(select(_Person).where(_Person.email == wanted, _LIVE))
            return _person_info(person) if person is not None else None

    def person_by_id(self, person_id: int) -> PersonInfo | None:
        """The person with this id, if any and their account wasn't deleted."""
        with self._sessions.begin() as session:
            person = session.get(_Person, person_id)
            if person is None or person.deleted_at is not None:
                return None
            return _person_info(person)

    def person_by_identity(self, issuer: str, subject: str) -> PersonInfo | None:
        """The person with this provider identity, if any and their account wasn't deleted."""
        with self._sessions.begin() as session:
            person = session.scalar(
                select(_Person).where(_Person.issuer == issuer, _Person.subject == subject, _LIVE)
            )
            return _person_info(person) if person is not None else None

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
            app = session.execute(
                select(_App, _Person)
                .join(_Person)
                .where(_Person.login == app_login, _App.name == app_name)
            ).one_or_none()
            if app is None:
                return False
            row, owner = app
            if owner.login == login and only_group is None:
                return True
            person = session.scalar(select(_Person).where(_Person.login == login))
            return person is not None and _holds(session, person.id, row.id, role, only_group)

    def visible_apps(self, login: str, *, only_group: str | None = None) -> list[AppInfo]:
        """Apps the person owns or holds a role in, sorted by owner and name, or with
        `only_group`, those the group gives them a role in."""
        with self._sessions.begin() as session:
            person = session.scalar(select(_Person).where(_Person.login == login))
            if person is None:
                return []
            reached = _App.id.in_(select(_held(person.id, only_group).c.app_id))
            if only_group is None:
                reached = or_(_App.owner_id == person.id, reached)
            rows = session.execute(
                select(_App, _Person)
                .join(_Person)
                .where(reached)
                .order_by(_Person.login, _App.name)
            )
            return [_info(row, owner.login) for row, owner in rows]

    def built_for_group(self, login: str, group: str) -> list[AppInfo]:
        """The person's own apps a token of theirs limited to the group may build, sorted by
        name: those it started for the group, drafts too. An app of theirs the group has but
        that was made elsewhere, it only uses."""
        with self._sessions.begin() as session:
            named = select(_Group.id).where(_Group.name == group).scalar_subquery()
            rows = session.scalars(
                select(_App)
                .join(_Person, _App.owner_id == _Person.id)
                .where(_Person.login == login, _App.made_for_group_id == named)
                .order_by(_App.name)
            )
            return [_info(row, login) for row in rows]

    def members(self, app_login: str, app_name: str) -> list[MembershipInfo]:
        """Members and their roles for an app."""
        with self._sessions.begin() as session:
            app = _app_row(session, app_login, app_name)
            if app is None:
                raise ValueError(f"there is no app {app_login}/{app_name}")
            member, owner = aliased(_Person), aliased(_Person)
            rows = session.execute(
                select(_Membership, member, _App, owner)
                .join(member, _Membership.person_id == member.id)
                .join(_App, _Membership.app_id == _App.id)
                .join(owner, _App.owner_id == owner.id)
                .where(_App.id == app.id)
                .order_by(member.login, _Membership.role)
            )
            return [_membership_info(*row) for row in rows]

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
        _aware(now)
        email = _email(email)
        role = _role(role)
        with self._sessions.begin() as session:
            # Before writing the share or the invitation, as a sign-in that claims one does, so
            # that the two take turns.
            app = _held_app(session, owner_login, app_name)
            if email == _owner_email(session, app):
                return "owner"
            person = session.scalar(select(_Person).where(_Person.email == email))
            if person is None:
                _add_invitation(session, app, email, role, now)
                return "shared"
            if person.login == owner_login:
                return "owner"
            _add_share(session, person.id, app.id, email, role, now)
            session.execute(
                delete(_Invitation).where(
                    _Invitation.app_id == app.id,
                    _Invitation.email == email,
                    _Invitation.role == role,
                )
            )
            return "shared"

    def accept_share(
        self, person_id: int, app_login: str, app_name: str, now: datetime
    ) -> list[str]:
        """Accept every role of a published app shared with this person, and return them: none
        when nothing waits for them there. A share of an app not published yet isn't shown, so
        it can't be accepted either."""
        _aware(now)
        with self._sessions.begin() as session:
            app = _app_row(session, app_login, app_name)
            if app is None or app.published_at is None:
                return []
            # The delete is the check: a share taken back, or accepted by another request,
            # since the app was read gives nothing.
            taken = delete(_Share).where(_Share.person_id == person_id, _Share.app_id == app.id)
            roles = sorted(session.scalars(taken.returning(_Share.role)))
            for role in roles:
                if _membership(session, person_id, app.id, role) is None:
                    session.add(
                        _Membership(person_id=person_id, app_id=app.id, role=role, created_at=now)
                    )
            return roles

    def decline_share(self, person_id: int, app_login: str, app_name: str) -> bool:
        """Drop every role of an app shared with this person. True when one waited."""
        with self._sessions.begin() as session:
            app = _app_row(session, app_login, app_name)
            if app is None:
                return False
            dropped = session.execute(
                delete(_Share).where(_Share.person_id == person_id, _Share.app_id == app.id)
            )
            return bool(getattr(dropped, "rowcount", 0))

    def pending_shares(self, person_id: int) -> list[PendingShare]:
        """The shares of published apps waiting for this person to accept them, by app."""
        with self._sessions.begin() as session:
            rows = session.execute(
                select(_Share, _App, _Person)
                .join(_App, _Share.app_id == _App.id)
                .join(_Person, _App.owner_id == _Person.id)
                .where(_Share.person_id == person_id, _App.published_at.is_not(None))
                .order_by(_Person.login, _App.name, _Share.role)
            )
            return [
                PendingShare(owner.login, app.name, share.role, share.created_at)
                for share, app, owner in rows
            ]

    def waiting_shares(self, app_login: str, app_name: str) -> list[WaitingShare]:
        """The shares of an app that their people haven't accepted yet, by email and role."""
        with self._sessions.begin() as session:
            app = _app_row(session, app_login, app_name)
            if app is None:
                raise ValueError(f"there is no app {app_login}/{app_name}")
            rows = session.execute(
                select(_Share, _Person)
                .join(_Person, _Share.person_id == _Person.id)
                .where(_Share.app_id == app.id)
                .order_by(_Share.email, _Share.role)
            )
            return [
                WaitingShare(share.email, _person_info(person), share.role, share.created_at)
                for share, person in rows
            ]

    def invite(
        self,
        owner_login: str,
        app_name: str,
        email: str,
        role: str,
        now: datetime,
    ) -> None:
        """Leave an invitation for an email, whether or not it is known yet."""
        _aware(now)
        email = _email(email)
        role = _role(role)
        with self._sessions.begin() as session:
            app = _owned_app(session, owner_login, app_name)
            _add_invitation(session, app, email, role, now)

    def pending_invitations(self, app_login: str, app_name: str) -> list[InvitationInfo]:
        """Invitations waiting for this app, sorted by email and role."""
        with self._sessions.begin() as session:
            app = _app_row(session, app_login, app_name)
            if app is None:
                raise ValueError(f"there is no app {app_login}/{app_name}")
            rows = session.execute(
                select(_Invitation, _App, _Person)
                .join(_App, _Invitation.app_id == _App.id)
                .join(_Person, _App.owner_id == _Person.id)
                .where(_App.id == app.id)
                .order_by(_Invitation.email, _Invitation.role)
            )
            return [
                InvitationInfo(_info(app_row, owner.login), row.email, row.role, row.created_at)
                for row, app_row, owner in rows
            ]

    def claim_invitations(self, person: PersonInfo, now: datetime) -> list[PendingShare]:
        """Turn this person's invitations into shares for them to accept, and those to groups
        into places in them to accept, and give the shares; safe to call twice, even at once.
        An invitation to a group stays while they are in `MAX_GROUPS` groups, for a later
        sign-in."""
        _aware(now)
        if person.email is None:
            return []
        with self._sessions.begin() as session:
            # By app, so that two claims at once hold their apps in the same order.
            rows = session.execute(
                select(_Invitation, _App, _Person)
                .join(_App, _Invitation.app_id == _App.id)
                .join(_Person, _App.owner_id == _Person.id)
                .where(_Invitation.email == person.email)
                .order_by(_App.id)
            ).all()
            claimed: list[PendingShare] = []
            for invitation, app_row, owner in rows:
                # Two sign-ins at once take the app's invitations in turn.
                _hold(session, _App, app_row.id)
                # The delete is the check: an invitation another sign-in claimed, or its owner
                # withdrew, since it was read gives nothing.
                taken = session.execute(delete(_Invitation).where(_Invitation.id == invitation.id))
                if not getattr(taken, "rowcount", 0):
                    continue
                if owner.id != person.id:
                    _add_share(
                        session, person.id, app_row.id, invitation.email, invitation.role, now
                    )
                    claimed.append(PendingShare(owner.login, app_row.name, invitation.role, now))
            _claim_groups(session, person.id, person.email)
            return claimed

    def remove_member(
        self, owner_login: str, app_name: str, person_id: int, role: str | None = None
    ) -> None:
        """Remove one person's memberships and the shares waiting for them, or only their
        membership as `role`; the owner cannot remove themselves."""
        with self._sessions.begin() as session:
            app = _owned_app(session, owner_login, app_name)
            person = session.get(_Person, person_id)
            if person is None:
                return
            if person.login == owner_login:
                raise ValueError("the owner cannot be removed from their own app")
            # The shares first: one accepted meanwhile is then a membership, removed with the
            # others.
            if role is None:
                session.execute(
                    delete(_Share).where(_Share.app_id == app.id, _Share.person_id == person_id)
                )
            held = delete(_Membership).where(
                _Membership.app_id == app.id, _Membership.person_id == person_id
            )
            session.execute(held if role is None else held.where(_Membership.role == role))

    def remove_share(self, owner_login: str, app_name: str, person_id: int, role: str) -> None:
        """Remove a share its person hasn't accepted yet."""
        with self._sessions.begin() as session:
            app = _owned_app(session, owner_login, app_name)
            session.execute(
                delete(_Share).where(
                    _Share.app_id == app.id, _Share.person_id == person_id, _Share.role == role
                )
            )

    def remove_invitation(self, owner_login: str, app_name: str, email: str, role: str) -> None:
        """Remove a pending invitation."""
        email = _email(email)
        with self._sessions.begin() as session:
            app = _owned_app(session, owner_login, app_name)
            session.execute(
                delete(_Invitation).where(
                    _Invitation.app_id == app.id,
                    _Invitation.email == email,
                    _Invitation.role == role,
                )
            )

    def name_taken(self, name: str) -> bool:
        """Whether a person has or had `name` as their login, or a group has it as its name:
        logins and groups' names are one namespace."""
        with self._sessions.begin() as session:
            return _name_taken(session, name)

    def make_group(self, name: str, now: datetime, *, by: int | None = None) -> GroupInfo:
        """Make a group named `name`, by the person `by`, who must be allowed to build and
        becomes its first manager, accepted, or with None, by the embedding app: such a group
        has no managers. Raises `GroupRefused` for a name that breaks the logins' rules, or
        that a person or a group has, and for a maker who may not build or is in
        `MAX_GROUPS` groups."""
        _aware(now)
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
                select(_GroupMember, _Group.name)
                .join(_Group, _Group.id == _GroupMember.group_id)
                .where(_GroupMember.person_id == person_id)
            )
            found = [
                PersonGroup(
                    name,
                    row.manager,
                    row.accepted_at is not None,
                    row.accepted_at or row.created_at,
                )
                for row, name in rows
            ]
            return sorted(found, key=lambda one: one.name)

    def group_inviter(self, person_id: int, name: str) -> str | None:
        """The login of whoever invited the person to the group with this name, while they
        wait to accept it: None once they accepted it, for someone the embedding app added,
        and for a group they aren't in."""
        with self._sessions.begin() as session:
            member = _membership_of(session, person_id, name)
            if member is None or member.accepted_at is not None or member.invited_by_id is None:
                return None
            return session.scalar(select(_Person.login).where(_Person.id == member.invited_by_id))

    def invite_to_group(self, name: str, email: str, now: datetime, *, by: int) -> None:
        """Invite an email to the group, by one of its managers: a known person becomes a
        member who waits to accept it, and an unknown email an invitation, which its first
        sign-in claims. Someone in it already, or invited already, changes nothing. Which of
        these happened is never told, nor anything that would tell it: until they accept,
        the group shows only the email. Raises `GroupRefused` for anyone but a manager, and
        for a group with `MAX_GROUP_MEMBERS` already, whoever the email is: refusing only some
        would tell who is in it."""
        _aware(now)
        email = _email(email)
        with self._sessions.begin() as session:
            # Before reading who is in it, so that two invitations at once see each other.
            group = _held_group(session, name, by)
            _room_in(session, group)
            person = session.scalar(select(_Person).where(_Person.email == email, _LIVE))
            member = None if person is None else _member_row(session, group.id, person.id)
            if member is not None:
                if member.accepted_at is None:
                    # The email typed last, as a share keeps it.
                    member.email = email
                return
            invited = session.scalar(
                select(_GroupInvitation).where(
                    _GroupInvitation.group_id == group.id, _GroupInvitation.email == email
                )
            )
            # A person in `MAX_GROUPS` groups gets an invitation instead, which a later sign-in
            # claims once they have room: refusing would tell that the email is theirs.
            joins = person is not None and _has_room(session, person)
            if invited is not None and not joins:
                return
            if person is None or not joins:
                session.add(
                    _GroupInvitation(
                        group_id=group.id, email=email, invited_by_id=by, created_at=now
                    )
                )
                return
            if invited is not None:
                session.delete(invited)
            session.add(
                _GroupMember(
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
        _aware(now)
        with self._sessions.begin() as session:
            group = _held_group(session, name, None)
            _add_accepted(session, group, login, now)

    def set_group_members(
        self, name: str, logins: Collection[str], now: datetime, *, make: bool = False
    ) -> bool:
        """Make the group's members exactly the people with these logins, for the embedding app:
        those missing are added, accepted, those waiting accept it, and anyone else in it is
        removed, as `leave_group` removes them. The same list again changes nothing. With
        `make`, a group that isn't there is made first, with no managers, in the same
        transaction, and True says it was. Raises `GroupRefused`, and changes nothing, makes
        nothing, when there is no such group, or one can't be made as `make_group` says, a
        login is nobody's, or someone added is in `MAX_GROUPS` groups, or the list and the
        group's invitations hold more than `MAX_GROUP_MEMBERS`."""
        _aware(now)
        wanted = {login.strip().lower() for login in logins}
        try:
            return self._set_group_members(name, wanted, now, make)
        except IntegrityError, _Raced:
            # Another request made it or deleted it meanwhile, and nothing was kept: it is set
            # as one found, or as one that isn't there.
            return self._set_group_members(name, wanted, now, make)

    def _set_group_members(self, name: str, wanted: set[str], now: datetime, make: bool) -> bool:
        """Set the group's members, as `set_group_members` says, in one transaction."""
        with self._sessions.begin() as session:
            made = make and _group_row(session, _group_name(name)) is None
            if made:
                try:
                    group = _new_group(session, _group_name(name), now, None)
                except GroupRefused:
                    if _group_row(session, _group_name(name)) is None:
                        raise
                    raise _Raced from None
            else:
                group = _managed(session, name, None)
            _hold(session, _Group, group.id)
            if _group_row(session, group.name) is None:
                raise _Raced
            for member, login in session.execute(
                select(_GroupMember, _Person.login)
                .join(_Person, _Person.id == _GroupMember.person_id)
                .where(_GroupMember.group_id == group.id)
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
        _aware(now)
        with self._sessions.begin() as session:
            # Before reading it, so that an invitation withdrawn meanwhile is gone.
            _hold(session, _Person, person_id)
            member = _membership_of(session, person_id, name)
            if member is None or member.accepted_at is not None:
                return False
            member.accepted_at = now
            return True

    def decline_group(self, person_id: int, name: str) -> bool:
        """Decline the group the person was invited to. False when no invitation of theirs
        waits there: one who accepted it leaves it with `leave_group`."""
        with self._sessions.begin() as session:
            member = _membership_of(session, person_id, name)
            if member is None or member.accepted_at is not None:
                return False
            _leave(session, member)
            return True

    def leave_group(self, person_id: int, name: str) -> bool:
        """Take the person out of the group, accepted or waiting, as `_leave` says. False when
        they weren't in it."""
        with self._sessions.begin() as session:
            member = _membership_of(session, person_id, name)
            if member is None:
                return False
            group = session.get_one(_Group, member.group_id)
            _leave(session, member)
            _settle(session, group)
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
                gone = session.execute(
                    delete(_GroupInvitation).where(
                        _GroupInvitation.group_id == group.id, _GroupInvitation.email == given
                    )
                )
                invited = bool(getattr(gone, "rowcount", 0))
                named = (_GroupMember.email == given) & _GroupMember.accepted_at.is_(None)
            else:
                person = select(_Person.id).where(_Person.login == given).scalar_subquery()
                named = _GroupMember.person_id == person
                if by is not None:
                    # Who waits shows by email alone, so a manager names only who accepted.
                    named &= _GroupMember.accepted_at.is_not(None)
            leaving = session.scalars(
                select(_GroupMember).where(_GroupMember.group_id == group.id, named)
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
            person = session.scalar(select(_Person.id).where(_Person.login == login))
            member = None if person is None else _member_row(session, group.id, person)
            if member is None or member.accepted_at is None:
                raise GroupRefused(
                    f"{login} isn't a member of {name}: only a member who accepted it manages it."
                )
            if not manager and member.manager and _manager_count(session, group.id) == 1:
                raise GroupRefused(
                    f"{login} is the only manager of {name}: make another member a manager first."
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
        _aware(now)
        role = _role(role)
        with self._sessions.begin() as session:
            # Before reading the owner's place in the group and what is shared, so that a share
            # takes turns with their removal from it, and with another share.
            app = _held_app(session, owner_login, app_name)
            if app.published_at is None:
                raise GroupRefused(
                    f"{owner_login}/{app_name} isn't published yet: publish it before you share it."
                )
            member = _membership_of(session, app.owner_id, group)
            if member is None or member.accepted_at is None:
                raise GroupRefused(
                    f"You aren't a member of a group named {group}: only its members share with it."
                )
            found = session.scalar(
                select(_GroupShare.id).where(
                    _GroupShare.group_id == member.group_id,
                    _GroupShare.app_id == app.id,
                    _GroupShare.role == role,
                )
            )
            if found is None:
                session.add(
                    _GroupShare(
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
            app = _owned_app(session, owner_login, app_name)
            row = _group_row(session, group)
            if row is None:
                return []
            query = select(_GroupShare).where(
                _GroupShare.group_id == row.id, _GroupShare.app_id == app.id
            )
            if roles is not None:
                query = query.where(_GroupShare.role.in_(roles))
            shares = session.scalars(query).all()
            for share in shares:
                session.delete(share)
            return sorted(share.role for share in shares)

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
        _aware(now)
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
        token = api_tokens.new_token()
        with self._sessions.begin() as session:
            # So that the tokens counted are all there are.
            _hold(session, _Person, person_id)
            # In the same transaction as the new token: one made while its maker is revoked
            # never outlives it.
            parent = _maker(session, person_id, made_by, now) if made_by is not None else None
            expires_at = _expires_at(now, days, parent)
            replaced: list[tuple[str, str]] = []
            if embedded:
                named = api_tokens.token_name(name, embedded=True)
                same = session.scalar(
                    select(_Token).where(_Token.person_id == person_id, _Token.name == named)
                )
                replaced = _revoke(session, same) if same is not None else []
            name, limits, apps = _new_token(session, person_id, name, limits, now, embedded)
            group_id = None if group is None else _token_group(session, person_id, group)
            row = _Token(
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
                session.add(_TokenLimit(token_id=row.id, app_id=app.id, role=limit.role))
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
        _aware(now)
        with self._sessions.begin() as session:
            if group is not None:
                _token_group(session, person_id, group)
            checked = None if group is not None else limits
            return _new_token(session, person_id, name, checked, now)[0]

    def tokens(self, person_id: int) -> list[TokenInfo]:
        """A person's tokens, newest first, each with the name of the token that made it."""
        with self._sessions.begin() as session:
            rows = session.execute(
                select(_Token, _Group.name)
                .outerjoin(_Group, _Group.id == _Token.group_id)
                .where(_Token.person_id == person_id)
                .order_by(_Token.created_at.desc(), _Token.id.desc())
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
                select(_Token.id, _Token.name).where(
                    _Token.person_id == person_id, _Token.public_id == public_id
                )
            ).one_or_none()
            return None if found is None else (found[0], found[1])

    def revoke_token(self, person_id: int, token_id: int) -> list[str] | None:
        """Revoke one of a person's tokens, and the tokens it made, at once, and give the names
        of those it made: None when there was no such token."""
        with self._sessions.begin() as session:
            # Before reading the tokens it made, as making one holds its person first: one made
            # meanwhile goes too.
            _hold(session, _Person, person_id)
            row = session.get(_Token, token_id)
            if row is None or row.person_id != person_id:
                return None
            return [name for _, name in _revoke(session, row)[1:]]

    def token_access(
        self, token: str, now: datetime
    ) -> tuple[PersonInfo, tuple[TokenLimit, ...] | None, api_tokens.ApiToken] | None:
        """The person a token acts as, the apps and roles it is limited to, None for
        everywhere, and its name, id and group, or None when it is no token of theirs. A token
        limited to a group has no apps, `()`, and its group's name in `ApiToken.group`: it
        reaches only what that group gives. A limited token with neither, whose apps are all
        gone, is no token. Its last use is kept to the minute. Raises `TokenExpired` for one
        that expired, whose use isn't kept."""
        _aware(now)
        if not api_tokens.is_token(token):
            return None
        wanted = api_tokens.digest(token)
        with self._sessions.begin() as session:
            found = session.execute(
                select(_Token, _Person, _Group.name)
                .join(_Person, _Token.person_id == _Person.id)
                .outerjoin(_Group, _Group.id == _Token.group_id)
                .where(_Token.hash == wanted, _LIVE)
            ).one_or_none()
            if found is None:
                return None
            row, person, group = found
            limits = _limits_of(session, [row.id]).get(row.id, ()) if row.limited else None
            named = api_tokens.ApiToken(row.name, row.public_id, row.limited, group)
            if _expired(row, now):
                assert row.expires_at is not None
                raise TokenExpired(_person_info(person), limits, named, row.expires_at)
            if limits == () and group is None:
                # A limited token whose apps are all gone works nowhere, never everywhere.
                return None
            last = row.last_used_at
            if last is None or (now - last).total_seconds() >= 60:
                if not _hold(session, _Token, row.id):
                    # Revoked since it was read.
                    return None
                row.last_used_at = now
            return _person_info(person), limits, named

    def add_webhook(
        self,
        login: str,
        name: str,
        role: str | None,
        url: str,
        now: datetime,
        *,
        made_by: str | None = None,
    ) -> WebhookInfo:
        """Add a webhook to the owner's app, calling `url` about the work of `role`, None in an
        app without roles, at its first generation. The caller checks the role against the
        live app and the address with `webhooks.check_url`. Raises `ValueError` when there is
        no such app, it has `MAX_WEBHOOKS` already, one calls `url` for `role` already, or the
        address is longer than `MAX_WEBHOOK_URL` or isn't ASCII."""
        _aware(now)
        if len(url) > MAX_WEBHOOK_URL:
            raise ValueError(
                f"A webhook's address is at most {MAX_WEBHOOK_URL} characters: use a shorter one."
            )
        if not url.isascii():
            # So that its index's row stays within what Postgres allows.
            raise ValueError(
                "A webhook's address is plain ASCII: percent-encode its path, and write its host "
                "in punycode, as xn--…"
            )
        named = "" if role is None else f" for {role}"
        already = f"{login}/{name} already calls this address{named}: use the webhook it has."
        with self._sessions.begin() as session:
            # So that the webhooks counted are all there are.
            app = _held_app(session, login, name)
            rows = session.scalars(select(_Webhook).where(_Webhook.app_id == app.id)).all()
            if any(row.role == role and row.url == url for row in rows):
                raise ValueError(already)
            if len(rows) >= MAX_WEBHOOKS:
                raise ValueError(
                    f"{login}/{name} has {MAX_WEBHOOKS} webhooks, the most an app may have. "
                    "Delete one it no longer needs first."
                )
            row = _Webhook(
                public_id=new_webhook_id(),
                app_id=app.id,
                role=role,
                url=url,
                generation=1,
                made_by=made_by,
                created_at=now,
            )
            session.add(row)
            try:
                session.flush()
            except IntegrityError:
                # The same, added by another request at the same moment.
                raise ValueError(already) from None
            return _webhook_info(row, login, name)

    def webhooks(self, login: str, name: str) -> list[WebhookInfo]:
        """The webhooks of the owner's app, oldest first: none when there is no such app."""
        with self._sessions.begin() as session:
            return _webhooks(session, _Person.login == login, _App.name == name)

    def all_webhooks(self) -> list[WebhookInfo]:
        """Every webhook of every app whose owner's account is open, by app, then oldest
        first."""
        with self._sessions.begin() as session:
            return _webhooks(session)

    def delete_webhook(self, login: str, name: str, webhook_id: str) -> bool:
        """Delete the owner's app's webhook with this public id, and say whether there was
        one."""
        with self._sessions.begin() as session:
            row = _webhook_row(session, login, name, webhook_id)
            if row is not None:
                session.delete(row)
            return row is not None

    def record_webhook_call(
        self,
        login: str,
        name: str,
        webhook_id: str,
        at: datetime,
        status: str,
        *,
        ok: bool,
        called: bool = True,
    ) -> WebhookInfo | None:
        """Keep the outcome of a webhook's call, made `at`: its short `status`, cut to
        `MAX_WEBHOOK_STATUS` characters, and since when its calls fail, from the first that
        isn't `ok` until one is. Without `called`, the status says why it isn't called, and
        as nothing was sent, it isn't failing and its last call stays as it was. The webhook
        as it is now, or None when it is gone, deleted while it was called."""
        _aware(at)
        with self._sessions.begin() as session:
            row = _webhook_row(session, login, name, webhook_id)
            if row is None or not _hold(session, _Webhook, row.id):
                return None
            row.last_status = status[:MAX_WEBHOOK_STATUS]
            if not called:
                row.failing_since = None
                return _webhook_info(row, login, name)
            row.last_called_at = at
            if ok:
                row.failing_since = None
            elif row.failing_since is None:
                row.failing_since = at
            return _webhook_info(row, login, name)

    def keep_error(
        self,
        login: str,
        name: str,
        error_id: str,
        now: datetime,
        caller: str,
        role: str | None,
        tool: str,
        text: str,
    ) -> bool:
        """Keep an error of the app's code, in a call, for the app's owner: at most
        `MAX_ERROR_TEXT` bytes of its text. Then drop the app's errors older than
        `ERRORS_KEPT_FOR`, and all but its last `ERRORS_KEPT`. False when there is no such app,
        and nothing is kept."""
        _aware(now)
        with self._sessions.begin() as session:
            app = _app_row(session, login, name)
            if app is not None:
                # Read again once held: the error of an app deleted meanwhile is nobody's.
                _hold(session, _App, app.id)
                app = _app_row(session, login, name)
            if app is None:
                return False
            # The tool's name is the one part a caller writes: any name may be asked for.
            _add_error(session, app.id, error_id, now, caller, role, tool[:100], text)
            return True

    def keep_start_error(
        self, login: str, name: str, now: datetime, text: str, new_id: Callable[[], str]
    ) -> str | None:
        """Keep the app's failed start for its owner, as `keep_error` keeps a call's error,
        under the id `new_id` gives, and drop all but the app's last `STARTS_KEPT` failed
        starts. Unless the app's latest error is a failed start with the same text, kept less
        than `SAME_START_FOR` ago: then it keeps nothing new, and `new_id` isn't called. The
        id it is kept under, or None when there is no such app."""
        _aware(now)
        text = _cut(text, MAX_ERROR_TEXT)
        with self._sessions.begin() as session:
            app = _app_row(session, login, name)
            if app is None:
                return None
            mine = _AppError.app_id == app.id
            latest = session.execute(
                select(_AppError.error_id, _AppError.tool, _AppError.text)
                .where(mine, _AppError.at >= now - SAME_START_FOR)
                .order_by(_AppError.id.desc())
                .limit(1)
            ).one_or_none()
            if latest is not None and latest.tool is None and latest.text == text:
                return latest.error_id
            error_id = new_id()
            _add_error(session, app.id, error_id, now, None, None, None, text)
            _keep_last(session, STARTS_KEPT, mine, _AppError.tool.is_(None))
            return error_id

    def drop_old_errors(self, now: datetime) -> None:
        """Drop every app's errors older than `ERRORS_KEPT_FOR`: those of an app that fails
        no more would otherwise stay, since `keep_error` drops only its own app's."""
        _aware(now)
        with self._sessions.begin() as session:
            session.execute(delete(_AppError).where(_AppError.at < now - ERRORS_KEPT_FOR))

    def errors(
        self, login: str, name: str, now: datetime, limit: int | None = None
    ) -> list[ErrorInfo]:
        """The app's errors kept for its owner, newest first, for a list: none older than
        `ERRORS_KEPT_FOR`, the latest `limit` only, if given, and of each text only its first
        `ERROR_START` characters. `error` gives one whole."""
        start = func.substr(_AppError.text, 1, ERROR_START)
        query = (
            _kept_errors(login, name, now, *_ERROR_FIELDS, start)
            .order_by(_AppError.id.desc())
            .limit(limit)
        )
        with self._sessions.begin() as session:
            return [ErrorInfo(*row) for row in session.execute(query)]

    def error_count(self, login: str, name: str, now: datetime) -> int:
        """How many of the app's errors are kept for its owner."""
        with self._sessions.begin() as session:
            return session.scalar(_kept_errors(login, name, now, func.count())) or 0

    def error(self, login: str, name: str, error_id: str, now: datetime) -> ErrorInfo | None:
        """One of the app's errors kept for its owner, by its id, or None when the app has no
        such error."""
        with self._sessions.begin() as session:
            found = session.execute(
                _kept_errors(login, name, now, *_ERROR_FIELDS, _AppError.text).where(
                    _AppError.error_id == error_id
                )
            ).one_or_none()
            return None if found is None else ErrorInfo(*found)

    def sandbox(self, login: str) -> SandboxInfo | None:
        """The owner's sandbox, or None when they have none yet: the sandbox they are
        assigned to, as an executor that gives each owner one of their own reads it."""
        shard = self.shard(login)
        if shard is None:
            return None
        return SandboxInfo(login, shard.name, shard.url, shard.token, shard.sdk, shard.ready_at)

    def note_apps_used(self, login: str, now: datetime) -> None:
        """Keep `now` as when the owner's apps or the builder were last used, unless their
        account was deleted."""
        _aware(now)
        with self._sessions.begin() as session:
            person = session.scalar(select(_Person).where(_Person.login == login, _LIVE))
            if person is not None:
                person.apps_last_used_at = now

    def apps_used_since(self, since: datetime) -> list[str]:
        """The owners whose apps or builder were used since `since`, the most recent first."""
        _aware(since)
        with self._sessions.begin() as session:
            query = (
                select(_Person.login)
                .where(_Person.apps_last_used_at >= since, _LIVE)
                .order_by(_Person.apps_last_used_at.desc(), _Person.login)
            )
            return list(session.scalars(query))

    def add_sandbox_time(self, seconds: Mapping[tuple[str, str], int]) -> None:
        """Add the seconds each owner's sandbox was busy, by their login and the month, to
        what is kept, in one transaction: a deleted account's too."""
        with self._sessions.begin() as session:
            for (login, month), more in seconds.items():
                person = session.scalar(select(_Person.id).where(_Person.login == login))
                if person is None:
                    continue
                row = session.get(_SandboxTime, (person, month))
                if row is None:
                    session.add(_SandboxTime(person_id=person, month=month, seconds=more))
                else:
                    row.seconds += more

    def sandbox_time(self, month: str) -> dict[str, int]:
        """The seconds each owner's sandbox was busy in `month`, by their login."""
        with self._sessions.begin() as session:
            query = (
                select(_Person.login, _SandboxTime.seconds)
                .join(_Person, _Person.id == _SandboxTime.person_id)
                .where(_SandboxTime.month == month)
            )
            return {login: seconds for login, seconds in session.execute(query)}

    def drop_sandbox_time_before(self, month: str) -> None:
        """Drop the sandbox time of every month before `month`."""
        with self._sessions.begin() as session:
            session.execute(delete(_SandboxTime).where(_SandboxTime.month < month))

    def sandbox_logins(self) -> list[str]:
        """The owners who have a sandbox, sorted."""
        with self._sessions.begin() as session:
            query = (
                select(_Person.login)
                .join(_SandboxOwner, _SandboxOwner.owner_id == _Person.id)
                .order_by(_Person.login)
            )
            return list(session.scalars(query))

    def save_sandbox(self, info: SandboxInfo) -> Shard:
        """Keep that the owner's sandbox of their own was set up as `info` says, and return
        it. One they share, or one made for several owners, is left to the others: they get
        one of their own. Raises `AccountDeleted` for a deleted account's login."""
        if info.ready_at is not None:
            _aware(info.ready_at)
        with self._sessions.begin() as session:
            row = _sandbox_of(session, info.login)
            if row is not None and (row.shared or len(_owners_of(session, row.id)) > 1):
                _drop_if_empty(session, _unassign(session, info.login))
            row = _assign(session, info.login, info.name, info.token, 1)
            row.name, row.url, row.token, row.sdk = info.name, info.url, info.token, info.sdk
            row.ready_at = info.ready_at
            # A sandbox written anew is the one that was asked for.
            row.forgotten_at = None
            session.flush()
            return _shard(session, row)

    def delete_sandbox(self, login: str) -> None:
        """Remove the owner from their sandbox, if they have one, and the sandbox once nobody
        is assigned to it."""
        with self._sessions.begin() as session:
            _drop_if_empty(session, _unassign(session, login))

    def assign_shard(self, login: str, name: str, token: str, *, shared_by: int = 1) -> Shard:
        """The sandbox the owner is assigned to, assigned first when they have none: another
        process may assign owners at the same time.

        With `shared_by` above 1, they join the oldest sandbox made for several owners that
        has fewer than that many, else a new one. With 1, they get one of their own. A new
        sandbox takes `name` and `token`, and isn't set up yet. Raises `AccountDeleted` for a
        deleted account's login.

        An owner already assigned is read, and nothing written. Each owner takes a seat in
        their sandbox that nobody else holds: one another process took meanwhile is looked
        for again, so that no sandbox ever holds more than `shared_by`.
        """
        with self._sessions.begin() as session:
            found = _assigned(session, login)
            if found is not None:
                return _shard(session, found)
        for attempt in range(SEAT_TRIES):
            try:
                with self._assigning, self._sessions.begin() as session:
                    return _shard(session, _assign(session, login, name, token, shared_by))
            except IntegrityError, _Raced:
                # Another process assigned this owner meanwhile, and theirs holds, or took the
                # seat this one was given, or the sandbox was dropped, and another is looked for.
                found = self.shard(login)
                if found is not None:
                    return found
                if attempt == SEAT_TRIES - 1:
                    raise
        raise AssertionError("unreachable")

    def shard(self, login: str) -> Shard | None:
        """The sandbox the owner is assigned to, with everyone assigned to it, or None."""
        with self._sessions.begin() as session:
            row = _sandbox_of(session, login)
            return None if row is None else _shard(session, row)

    def shard_at(self, shard_id: int) -> Shard | None:
        """The sandbox with this ID, with everyone assigned to it, or None once it is gone."""
        with self._sessions.begin() as session:
            row = session.get(_Sandbox, shard_id)
            return None if row is None else _shard(session, row)

    def shards(self) -> list[Shard]:
        """Every sandbox, with the owners assigned to it, the oldest first."""
        with self._sessions.begin() as session:
            return _shards(session)

    def shard_set_up(self, shard_id: int, url: str, sdk: str, now: datetime) -> Shard | None:
        """Keep that the sandbox was set up, at `url` and for this SDK, so that nothing asks
        for it to be set up again. None when it was removed meanwhile."""
        _aware(now)
        with self._sessions.begin() as session:
            row = session.get(_Sandbox, shard_id)
            if row is None:
                return None
            row.url, row.sdk, row.ready_at, row.forgotten_at = url, sdk, now, None
            return _shard(session, row)

    def shard_torn_down(self, shard_id: int, token: str) -> None:
        """Keep that the sandbox is being set up again, with `token`: it is no longer ready,
        and nothing asks for that any more."""
        with self._sessions.begin() as session:
            row = session.get(_Sandbox, shard_id)
            if row is not None:
                row.ready_at = row.forgotten_at = None
                row.token = token

    def unassign_shard(self, login: str) -> Shard | None:
        """Remove the owner from the sandbox they are assigned to, and return it as that
        leaves it: with no owner, it is the caller's to destroy, then to drop with
        `drop_shard`. None when they were assigned to none."""
        with self._sessions.begin() as session:
            row = _unassign(session, login)
            return None if row is None else _shard(session, row)

    def drop_shard(self, shard_id: int, *, with_owners: bool = False) -> None:
        """Remove the record of a sandbox that was destroyed: one an owner was assigned to
        meanwhile is kept, unless `with_owners`, which leaves them to be assigned again."""
        with self._sessions.begin() as session:
            row = session.get(_Sandbox, shard_id)
            if row is not None and with_owners:
                session.execute(delete(_SandboxOwner).where(_SandboxOwner.sandbox_id == row.id))
            _drop_if_empty(session, row)

    def forget_shard(self, login: str, now: datetime) -> Shard | None:
        """Ask for the sandbox the owner is assigned to to be set up again, for everyone
        assigned to it, and return it. None when they are assigned to none."""
        _aware(now)
        with self._sessions.begin() as session:
            row = _sandbox_of(session, login)
            if row is None or not _hold(session, _Sandbox, row.id):
                return None
            row.forgotten_at = now
            return _shard(session, row)

    def forgotten_shards(self) -> list[Shard]:
        """The sandboxes asked to be set up again, the oldest first."""
        with self._sessions.begin() as session:
            return _shards(session, _Sandbox.forgotten_at.is_not(None))

    def ping(self) -> None:
        """Read one row of a real table, or raise: SQLite's `SELECT 1` never reads the file."""
        with self._sessions.begin() as session:
            session.execute(select(_Person.id).limit(1)).all()

    def close(self) -> None:
        """Close the engine."""
        self._engine.dispose()


def _sandbox_of(session: Session, login: str) -> _Sandbox | None:
    """The sandbox the person with this login is assigned to, a deleted account's too, or
    None."""
    return session.scalar(
        select(_Sandbox)
        .join(_SandboxOwner, _SandboxOwner.sandbox_id == _Sandbox.id)
        .join(_Person, _Person.id == _SandboxOwner.owner_id)
        .where(_Person.login == login)
    )


def _assigned(session: Session, login: str) -> _Sandbox | None:
    """The sandbox the owner with this login is assigned to, read and nothing written, or
    None. A deleted account's login is refused with `AccountDeleted`."""
    deleted = select(_Person.id).where(_Person.login == login, _Person.deleted_at.is_not(None))
    if session.scalar(deleted) is not None:
        raise AccountDeleted(_deleted(login))
    return _sandbox_of(session, login)


def _assign(session: Session, login: str, name: str, token: str, shared_by: int) -> _Sandbox:
    """What `Database.assign_shard` does, once: a new owner takes the lowest free seat of a
    sandbox. A seat taken meanwhile raises `IntegrityError` at the end, and a sandbox dropped
    meanwhile `_Raced`."""
    found = _assigned(session, login)
    if found is not None:
        return found
    owner = _person_for_login(session, login, datetime.now(UTC))
    row, seat = _with_room(session, shared_by) if shared_by > 1 else (None, 0)
    if row is None:
        # One an earlier removal left with nobody, under the same name, is taken as it is:
        # its record names what may still be there.
        row = _ownerless(session, name)
    if row is None:
        row = _Sandbox(name=name, url="", token=token, sdk="", shared=shared_by > 1)
        session.add(row)
        session.flush()
    session.add(_SandboxOwner(owner_id=owner.id, sandbox_id=row.id, seat=seat))
    session.flush()
    if session.scalar(select(_Sandbox.id).where(_Sandbox.id == row.id)) is None:
        raise _Raced
    return row


def _unassign(session: Session, login: str) -> _Sandbox | None:
    """Remove the person with this login from the sandbox they are assigned to, and return
    that sandbox, or None when they were assigned to none."""
    row = _sandbox_of(session, login)
    if row is not None:
        person = select(_Person.id).where(_Person.login == login).scalar_subquery()
        session.execute(delete(_SandboxOwner).where(_SandboxOwner.owner_id == person))
    return row


def _drop_if_empty(session: Session, row: _Sandbox | None) -> None:
    """Remove the record of a sandbox nobody is assigned to."""
    if row is not None:
        # One statement, so that an owner assigned meanwhile keeps it.
        assigned = select(_SandboxOwner.owner_id).where(_SandboxOwner.sandbox_id == row.id)
        session.execute(delete(_Sandbox).where(_Sandbox.id == row.id, ~assigned.exists()))


def _owners_of(session: Session, sandbox_id: int) -> tuple[tuple[int, str], ...]:
    """The ID and login of each owner assigned to a sandbox, by ID."""
    query = (
        select(_Person.id, _Person.login)
        .join(_SandboxOwner, _SandboxOwner.owner_id == _Person.id)
        .where(_SandboxOwner.sandbox_id == sandbox_id)
        .order_by(_Person.id)
    )
    return tuple((one, login) for one, login in session.execute(query))


def _shard(session: Session, row: _Sandbox) -> Shard:
    return _as_shard(row, _owners_of(session, row.id))


def _shards(session: Session, *where: Any) -> list[Shard]:
    """The sandboxes that match `where`, each with its owners, the oldest first, in one
    query."""
    query = (
        select(_Sandbox, _Person.id, _Person.login)
        .outerjoin(_SandboxOwner, _SandboxOwner.sandbox_id == _Sandbox.id)
        .outerjoin(_Person, _Person.id == _SandboxOwner.owner_id)
        .where(*where)
        .order_by(_Sandbox.id, _Person.id)
    )
    found: dict[int, tuple[_Sandbox, list[tuple[int, str]]]] = {}
    for row, person_id, login in session.execute(query):
        owners = found.setdefault(row.id, (row, []))[1]
        if person_id is not None:
            owners.append((person_id, login))
    return [_as_shard(row, tuple(owners)) for row, owners in found.values()]


def _as_shard(row: _Sandbox, owners: tuple[tuple[int, str], ...]) -> Shard:
    return Shard(
        row.id,
        row.name,
        row.url,
        row.token,
        row.sdk,
        row.ready_at,
        row.shared,
        row.forgotten_at,
        owners,
    )


def _with_room(session: Session, shared_by: int) -> tuple[_Sandbox | None, int]:
    """The oldest sandbox made for several owners that fewer than `shared_by` are assigned
    to, and its lowest free seat, or None and seat 0."""
    assigned = (
        select(func.count())
        .where(_SandboxOwner.sandbox_id == _Sandbox.id)
        .correlate(_Sandbox)
        .scalar_subquery()
    )
    query = select(_Sandbox).where(_Sandbox.shared, assigned < shared_by).order_by(_Sandbox.id)
    for row in session.scalars(query):
        seat = _free_seat(session, row.id, shared_by)
        # Another process may have filled it since it was counted.
        if seat is not None:
            return row, seat
    return None, 0


def _free_seat(session: Session, sandbox_id: int, shared_by: int) -> int | None:
    """The lowest seat below `shared_by` that nobody holds in a sandbox, or None."""
    query = select(_SandboxOwner.seat).where(_SandboxOwner.sandbox_id == sandbox_id)
    return min(set(range(shared_by)) - set(session.scalars(query)), default=None)


def _ownerless(session: Session, name: str) -> _Sandbox | None:
    """The oldest sandbox with this name that nobody is assigned to, or None."""
    assigned = select(_SandboxOwner.owner_id).where(_SandboxOwner.sandbox_id == _Sandbox.id)
    query = select(_Sandbox).where(_Sandbox.name == name, ~assigned.exists())
    return session.scalars(query.order_by(_Sandbox.id).limit(1)).first()


def _hold(
    session: Session,
    table: type[_App | _Group | _Person | _Sandbox | _Token | _Webhook],
    row_id: int,
) -> bool:
    """Write the row `row_id` of `table` first in the session's transaction: it holds back any
    other transaction that does the same, in any process, until this one ends, so that what
    it counts next is all there is. False when the row is gone, deleted since it was read."""
    held = session.execute(update(table).where(table.id == row_id).values(id=table.id))
    return bool(getattr(held, "rowcount", 0))


def _aware(value: datetime) -> None:
    if value.tzinfo is None:
        raise ValueError("a time needs its offset")


def _cut(text: str, limit: int) -> str:
    """`text` in at most `limit` bytes of UTF-8: whole, or its start and its end around a line
    saying it was cut. The end of a traceback says where the error was raised."""
    raw = text.encode()
    if len(raw) <= limit:
        return text
    mark = f"\n[cut to {limit // 1024} KB]\n".encode()
    start = limit // 4
    end = limit - start - len(mark)
    # A character cut in two, on either side, is left out.
    return (raw[:start] + mark + raw[-end:]).decode(errors="ignore")


def _add_error(
    session: Session,
    app_id: int,
    error_id: str,
    now: datetime,
    caller: str | None,
    role: str | None,
    tool: str | None,
    text: str,
) -> None:
    """Add an error of the app `app_id`, with at most `MAX_ERROR_TEXT` bytes of its text. Then
    drop the app's errors older than `ERRORS_KEPT_FOR`, and all but its last `ERRORS_KEPT`."""
    session.add(
        _AppError(
            app_id=app_id,
            error_id=error_id,
            at=now,
            caller=caller,
            role=role,
            tool=tool,
            text=_cut(text, MAX_ERROR_TEXT),
        )
    )
    session.flush()
    mine = _AppError.app_id == app_id
    session.execute(delete(_AppError).where(mine, _AppError.at < now - ERRORS_KEPT_FOR))
    _keep_last(session, ERRORS_KEPT, mine)


def _keep_last(session: Session, most: int, *where: Any) -> None:
    """Drop all but the last `most` of the errors `where` picks."""
    kept = select(_AppError.id).where(*where).order_by(_AppError.id.desc())
    oldest = session.scalar(kept.offset(most - 1).limit(1))
    if oldest is not None:
        session.execute(delete(_AppError).where(*where, _AppError.id < oldest))


def _kept_errors(login: str, name: str, now: datetime, *columns: Any) -> Any:
    """The query for `columns` of an app's errors that are still kept at `now`."""
    _aware(now)
    return (
        select(*columns)
        .select_from(_AppError)
        .join(_App, _AppError.app_id == _App.id)
        .join(_Person, _App.owner_id == _Person.id)
        .where(_Person.login == login, _App.name == name, _AppError.at >= now - ERRORS_KEPT_FOR)
    )


def _known_person(
    session: Session, issuer: str, subject: str, email: str | None, now: datetime
) -> _Person | None:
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
        select(_Person).where(_Person.issuer == issuer, _Person.subject == subject, _LIVE)
    )
    if email is None:
        return person
    other = session.scalar(select(_Person).where(_Person.email == email, _LIVE))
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


def _embeddable(holder: _Person, email: str, subject: str) -> None:
    """Refuse to make the embedding app's account where `holder` has its login, unless it is
    that account already, or one waiting for its identity, both with `email`, or one waiting
    with no email, as `cliquet-server import --owner` makes, which takes it. Raises
    `AccountDeleted` and `LoginTaken`, with what to do."""
    login = holder.login
    if holder.deleted_at is not None:
        raise AccountDeleted(_deleted(login))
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


def _waiting(person: _Person) -> bool:
    """Whether the person has no identity, and so waits for a sign-in with their email."""
    return person.issuer is None and person.subject is None


def _holds_nothing(session: Session, person_id: int) -> bool:
    """Whether the person owns no app, a draft included, and holds no membership, share,
    place in a group or token: nothing that deleting their account would lose."""
    held = (
        select(_App.id).where(_App.owner_id == person_id),
        select(_Membership.id).where(_Membership.person_id == person_id),
        select(_Share.id).where(_Share.person_id == person_id),
        select(_GroupMember.id).where(_GroupMember.person_id == person_id),
        select(_Token.id).where(_Token.person_id == person_id),
    )
    return all(session.scalar(query.limit(1)) is None for query in held)


def _join(session: Session, person: _Person, waiting: _Person, now: datetime) -> _Person:
    """Give the account `waiting` for the person's verified email their identity and their
    rights, and close theirs, which holds nothing, as deleting an account does: its login
    stays reserved, and a session that holds its id finds nobody."""
    identity = person.issuer, person.subject
    rights = _person_info(person).rights | _person_info(waiting).rights
    _close(session, person, now)
    # The identity is free before the waiting account takes it.
    session.flush()
    waiting.issuer, waiting.subject = identity
    waiting.email_verified = True
    waiting.rights = json.dumps(sorted(rights))
    return waiting


def _person_for_login(
    session: Session, login: str, now: datetime, email: str | None = None
) -> _Person:
    """The person row for an owner login, made with no provider identity when it is new.

    A new login follows the rules a chosen one does, and is no group's name, or raises
    `LoginTaken`. With `email`, a person with no identity yet waits for that email. A deleted
    account's login is refused with `AccountDeleted`.
    """
    person = session.scalar(select(_Person).where(_Person.login == login))
    if person is not None and person.deleted_at is not None:
        raise AccountDeleted(_deleted(login))
    if email is not None and (person is None or person.email != email):
        if person is not None and person.issuer is not None:
            raise ValueError(f"{login} has already signed in: leave out --email")
        other = session.scalar(select(_Person).where(_Person.email == email))
        if other is not None:
            raise ValueError(f"another person already uses the email {email!r}")
    if person is None:
        refusal = login_problem(login)
        if refusal is not None:
            raise LoginRefused(refusal)
        if _name_taken(session, login):
            raise _taken_by_group(login)
        person = _Person(login=login, email=email, created_at=now)
        session.add(person)
        session.flush()
    elif email is not None and person.issuer is None:
        person.email = email
    return person


def _close(session: Session, person: _Person, now: datetime) -> Forgotten:
    """Close the person's account, as `Database.close_account` says, and say what was
    forgotten of their identity."""
    forgotten = Forgotten(person.issuer, person.subject, person.email)
    if person.deleted_at is None:
        person.deleted_at = now
    tokens = select(_Token.id).where(_Token.person_id == person.id)
    session.execute(delete(_TokenLimit).where(_TokenLimit.token_id.in_(tokens)))
    session.execute(delete(_Token).where(_Token.person_id == person.id))
    session.execute(delete(_Membership).where(_Membership.person_id == person.id))
    session.execute(delete(_Share).where(_Share.person_id == person.id))
    if person.email is not None:
        session.execute(delete(_Invitation).where(_Invitation.email == person.email))
        session.execute(delete(_GroupInvitation).where(_GroupInvitation.email == person.email))
    for member in session.scalars(
        select(_GroupMember).where(_GroupMember.person_id == person.id)
    ).all():
        group = session.get_one(_Group, member.group_id)
        _leave(session, member)
        _settle(session, group)
    owned = select(_App.id).where(_App.owner_id == person.id)
    session.execute(delete(_Membership).where(_Membership.app_id.in_(owned)))
    session.execute(delete(_Share).where(_Share.app_id.in_(owned)))
    session.execute(delete(_Invitation).where(_Invitation.app_id.in_(owned)))
    session.execute(delete(_GroupShare).where(_GroupShare.app_id.in_(owned)))
    session.execute(delete(_TokenLimit).where(_TokenLimit.app_id.in_(owned)))
    # Nobody's runner is called about apps on their way out.
    session.execute(delete(_Webhook).where(_Webhook.app_id.in_(owned)))
    person.issuer = person.subject = person.email = None
    person.rights = "[]"
    person.apps_last_used_at = None
    return forgotten


def _info(row: _App, login: str) -> AppInfo:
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


def _set_look(row: _App, accent: str | None, icon: str | None, title: str | None) -> None:
    if accent is not None and not ACCENT.fullmatch(accent):
        raise ValueError(f"an accent is written #rrggbb: {accent!r} is not one")
    if title is not None and (problem := title_problem(title)) is not None:
        raise ValueError(f"{title!r} can't be an app's title: {problem}")
    if title is None:
        row.titled = None
    elif row.titled is None:
        row.titled = _AppTitle(app_id=row.id, title=title)
    else:
        row.titled.title = title
    look = row.look
    if look is None:
        look = row.look = _AppLook(app_id=row.id)
    look.accent = accent
    look.icon = icon


def _email(value: str) -> str:
    email = value.strip().lower()
    if not is_email(email):
        raise ValueError(f"{value!r} is not an email address")
    return email


def _role(value: str) -> str:
    role = value.strip()
    if not role:
        raise ValueError("a membership needs a role")
    return role


def _person_info(row: _Person) -> PersonInfo:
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


def _deleted(login: str) -> str:
    """Why a deleted account's login is refused, and what to do."""
    return (
        f"The account {login} was deleted, and its login is kept so that nobody takes it: "
        "use another login."
    )


def _token_info(
    row: _Token,
    limits: tuple[TokenLimit, ...] | None,
    made_by: str | None,
    group: str | None = None,
) -> TokenInfo:
    return TokenInfo(
        row.id,
        row.name,
        row.created_at,
        row.last_used_at,
        limits,
        row.public_id,
        made_by,
        row.expires_at,
        group,
    )


def _token_group(session: Session, person_id: int, name: str) -> int:
    """The id of the group a new token is limited to, once its person accepted it. Raises
    `ValueError`."""
    member = _membership_of(session, person_id, name)
    if member is None or member.accepted_at is None:
        raise ValueError(
            f"You aren't a member of a group named {name}: limit the token to one of yours."
        )
    return member.group_id


def _maker(session: Session, person_id: int, public_id: str, now: datetime) -> _Token:
    """The person's token, by its public id, that makes another. Raises `ValueError` when it
    is gone, revoked meanwhile, expired meanwhile, or limited, as a limited token makes
    none."""
    row = session.scalar(
        select(_Token).where(_Token.person_id == person_id, _Token.public_id == public_id)
    )
    if row is None:
        raise ValueError("The token you are using was revoked: it makes no token any more.")
    if _expired(row, now):
        raise ValueError("The token you are using expired: it makes no token any more.")
    if row.limited:
        raise ValueError(
            "A token limited to apps makes no token: use a token for everywhere, or sign in."
        )
    return row


def _revoke(session: Session, row: _Token) -> list[tuple[str, str]]:
    """Revoke a token and the tokens it made, and give the public id and name of each, that
    one first, then those it made, oldest first."""
    # One level deep: a token made by a token is limited, and a limited token makes none, as
    # `create_token` refuses, so the tokens it made made none in turn.
    made = session.execute(
        select(_Token.id, _Token.public_id, _Token.name)
        .where(_Token.person_id == row.person_id, _Token.made_by == row.id)
        .order_by(_Token.id)
    ).all()
    gone = [(row.public_id, row.name), *((one.public_id, one.name) for one in made)]
    ids = [*(one.id for one in made), row.id]
    session.execute(delete(_TokenLimit).where(_TokenLimit.token_id.in_(ids)))
    session.execute(delete(_Token).where(_Token.id.in_(ids)))
    return gone


def _expired(row: _Token, now: datetime) -> bool:
    """Whether a token no longer works, at `now`."""
    return row.expires_at is not None and row.expires_at <= now


def _expires_at(now: datetime, days: int | None, maker: _Token | None) -> datetime | None:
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
        select(_TokenLimit.token_id, _TokenLimit.role, _App.name, _Person.login)
        .join(_App, _TokenLimit.app_id == _App.id)
        .join(_Person, _App.owner_id == _Person.id)
        .where(_TokenLimit.token_id.in_(token_ids))
    )
    found: dict[int, list[TokenLimit]] = {}
    for token_id, role, name, login in rows:
        found.setdefault(token_id, []).append(TokenLimit(login, name, role))
    return {token_id: tuple(sorted(limits, key=_by_app)) for token_id, limits in found.items()}


def _by_app(limit: TokenLimit) -> tuple[str, str]:
    """A limit's place among a token's: by its app's owner then name, the same in Python
    whatever the database's collation."""
    return limit.login, limit.name


def _new_token(
    session: Session,
    person_id: int,
    name: str,
    limits: Sequence[TokenLimit] | None,
    now: datetime,
    embedded: bool = False,
) -> tuple[str, tuple[TokenLimit, ...] | None, list[tuple[_App, TokenLimit]]]:
    """A new token of the person's: its name, trimmed, its limits, in the order of their
    apps' names, and the app of each. Raises `ValueError` for a name that isn't one, as
    `token_name` says with `embedded`, or that the person already gave a token, expired or
    not, when they have the most tokens there may be, expired ones included, or for limits
    they may not have."""
    name = api_tokens.token_name(name, embedded=embedded)
    ordered = _checked_limits(limits) if limits is not None else None
    person = session.get(_Person, person_id)
    if person is None:
        raise ValueError("there is no such person")
    apps = [(_limit_app(session, person, one), one) for one in ordered or ()]
    mine = session.scalars(select(_Token).where(_Token.person_id == person_id)).all()
    same = next((one for one in mine if one.name == name), None)
    if same is not None and _expired(same, now):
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


def _limit_app(session: Session, person: _Person, limit: TokenLimit) -> _App:
    """The app a new token is limited to, once the person may use it as the limit's role.
    Raises `ValueError`."""
    app = _app_row(session, limit.login, limit.name)
    if app is None or app.published_at is None:
        raise ValueError(f"There is no app {limit.login}/{limit.name} to limit a token to.")
    if app.owner_id != person.id and not _holds(session, person.id, app.id, limit.role):
        raise ValueError(
            f"You don't hold the role {limit.role} in {limit.login}/{limit.name}: "
            "choose one of your roles."
        )
    return app


def _membership_info(
    membership: _Membership, person: _Person, app: _App, owner: _Person
) -> MembershipInfo:
    return MembershipInfo(
        person=_person_info(person),
        app=_info(app, owner.login),
        role=membership.role,
        created_at=membership.created_at,
    )


def _app_row(session: Session, login: str, name: str) -> _App | None:
    return session.scalar(
        select(_App).join(_Person).where(_Person.login == login, _App.name == name)
    )


def _owned_app(session: Session, owner_login: str, app_name: str) -> _App:
    app = _app_row(session, owner_login, app_name)
    if app is not None:
        return app
    if session.scalar(select(_App).where(_App.name == app_name)) is not None:
        raise ValueError(f"{owner_login} is not the owner of {app_name}")
    raise ValueError(f"there is no app {owner_login}/{app_name}")


def _held_app(session: Session, owner_login: str, app_name: str) -> _App:
    """The app `_owned_app` finds, held as `_hold` says and read again, so that one deleted
    before it was held is refused as missing: what is written for it would be the next app's,
    as SQLite gives a deleted row's number to the next one."""
    _hold(session, _App, _owned_app(session, owner_login, app_name).id)
    return _owned_app(session, owner_login, app_name)


def _owner_email(session: Session, app: _App) -> str:
    """The email of the app's owner when a person row records it, else an impossible value."""
    owner = session.get(_Person, app.owner_id)
    return owner.email or "" if owner is not None else ""


def _name_taken(session: Session, name: str) -> bool:
    """Whether a person has or had `name` as their login, as a deleted account's is kept, or
    a group has it as its name: logins and groups' names are one namespace."""
    person = select(_Person.id).where(_Person.login == name)
    group = select(_Group.id).where(_Group.name == name)
    return any(session.scalar(query.limit(1)) is not None for query in (person, group))


def _taken_by_group(login: str) -> LoginTaken:
    """Why a login a group has as its name is refused, and what to do."""
    return LoginTaken(f"A group is named {login!r}, and no login may be: choose another one.")


def _group_name(name: str) -> str:
    """A group's name as it is kept. Raises `GroupRefused` when it breaks the logins' rules."""
    name = name.strip().lower()
    if (problem := login_problem(name, "group name")) is not None:
        raise GroupRefused(problem)
    return name


def _name_refused(name: str) -> GroupRefused:
    """Why a group can't take a name a person or a group has."""
    return GroupRefused(f"The name {name!r} is taken: choose another one.")


def _new_group(session: Session, name: str, now: datetime, by: int | None) -> _Group:
    """Make a group, as `Database.make_group` says, its name already checked. Raises
    `GroupRefused`, and `IntegrityError` when another request takes the name meanwhile."""
    if _name_taken(session, name):
        raise _name_refused(name)
    if by is not None:
        maker = session.get(_Person, by)
        if maker is None or not may(_person_info(maker), Right.BUILD):
            raise GroupRefused(
                "Making a group isn't open to you on this server, as building apps isn't: "
                "ask its operator."
            )
        if not _has_room(session, maker):
            raise GroupRefused(
                f"You are in {MAX_GROUPS} groups, the most a person may be in: leave one first."
            )
    group = _Group(name=name, made_by_id=by, created_at=now)
    session.add(group)
    session.flush()
    if by is not None:
        session.add(
            _GroupMember(
                group_id=group.id, person_id=by, manager=True, accepted_at=now, created_at=now
            )
        )
        session.flush()
    return group


def _group_row(session: Session, name: str) -> _Group | None:
    return session.scalar(select(_Group).where(_Group.name == name))


def _member_row(session: Session, group_id: int, person_id: int) -> _GroupMember | None:
    """The person's place in the group, accepted or waiting, if they have one."""
    return session.scalar(
        select(_GroupMember).where(
            _GroupMember.group_id == group_id, _GroupMember.person_id == person_id
        )
    )


def _membership_of(session: Session, person_id: int, name: str) -> _GroupMember | None:
    """The person's place in the group with this name, accepted or waiting, if they have one."""
    return session.scalar(
        select(_GroupMember)
        .join(_Group, _Group.id == _GroupMember.group_id)
        .where(_GroupMember.person_id == person_id, _Group.name == name)
    )


def _manager_count(session: Session, group_id: int) -> int:
    """How many managers the group has, who all accepted it."""
    count = select(func.count()).select_from(_GroupMember)
    count = count.where(_GroupMember.group_id == group_id, _GroupMember.manager)
    return session.scalar(count) or 0


def _managed(session: Session, name: str, by: int | None) -> _Group:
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


def _held_group(session: Session, name: str, by: int | None) -> _Group:
    """The group `_managed` finds, held and read again as `_held_app` does an app."""
    _hold(session, _Group, _managed(session, name, by).id)
    return _managed(session, name, by)


def _room_in(session: Session, group: _Group) -> None:
    """Raise `GroupRefused` when the group holds `MAX_GROUP_MEMBERS` people, those waiting
    and those invited by an email with no account included. It holds the group's row, so that
    two people added at once count each other."""
    _hold(session, _Group, group.id)
    held = (
        select(func.count()).select_from(_GroupMember).where(_GroupMember.group_id == group.id),
        select(func.count())
        .select_from(_GroupInvitation)
        .where(_GroupInvitation.group_id == group.id),
    )
    if sum(session.scalar(query) or 0 for query in held) >= MAX_GROUP_MEMBERS:
        raise GroupRefused(
            f"{group.name} has {MAX_GROUP_MEMBERS} members and invitations, the most a group "
            "may have: remove one first."
        )


def _has_room(session: Session, person: _Person) -> bool:
    """Whether the person is in fewer than `MAX_GROUPS` groups, accepted or waiting. It holds
    the person's row, so that two groups added at once count each other."""
    _hold(session, _Person, person.id)
    count = select(func.count()).select_from(_GroupMember)
    count = count.where(_GroupMember.person_id == person.id)
    return (session.scalar(count) or 0) < MAX_GROUPS


def _add_accepted(session: Session, group: _Group, login: str, now: datetime) -> None:
    """Add the person with this login to the group, accepted, as `Database.add_to_group`
    says."""
    person = session.scalar(select(_Person).where(_Person.login == login, _LIVE))
    if person is None:
        raise GroupRefused(f"Nobody has the login {login!r} here: make the account first.")
    # Before reading who is in it, so that two adds at once see each other.
    _hold(session, _Group, group.id)
    member = _member_row(session, group.id, person.id)
    if member is not None:
        if member.accepted_at is None:
            member.accepted_at = now
        return
    if person.email is not None:
        # Their own invitation makes room for them: they take its place.
        session.execute(
            delete(_GroupInvitation).where(
                _GroupInvitation.group_id == group.id, _GroupInvitation.email == person.email
            )
        )
    _room_in(session, group)
    if not _has_room(session, person):
        raise GroupRefused(
            f"{login} is in {MAX_GROUPS} groups, the most a person may be in: take them out of "
            "one first."
        )
    session.add(
        _GroupMember(group_id=group.id, person_id=person.id, accepted_at=now, created_at=now)
    )
    session.flush()


def _claim_groups(session: Session, person_id: int, email: str) -> None:
    """Turn the invitations to groups for the person's email into places to accept, each as
    the manager made it, while they have room."""
    person = session.get_one(_Person, person_id)
    # By group, so that two claims at once hold their groups in the same order.
    invitations = (
        select(_GroupInvitation)
        .where(_GroupInvitation.email == email)
        .order_by(_GroupInvitation.group_id)
    )
    for invitation in session.scalars(invitations).all():
        # Before reading who is in it, so that two sign-ins at once, or an invitation made
        # meanwhile, see each other.
        _hold(session, _Group, invitation.group_id)
        member = _member_row(session, invitation.group_id, person_id)
        if member is None and not _has_room(session, person):
            continue
        # The delete is the check: an invitation another sign-in claimed, or a manager
        # withdrew, since it was read gives nothing.
        taken = session.execute(
            delete(_GroupInvitation).where(_GroupInvitation.id == invitation.id)
        )
        if not getattr(taken, "rowcount", 0):
            continue
        if member is None:
            session.add(
                _GroupMember(
                    group_id=invitation.group_id,
                    person_id=person_id,
                    email=invitation.email,
                    invited_by_id=invitation.invited_by_id,
                    created_at=invitation.created_at,
                )
            )
        session.flush()


def _leave(session: Session, member: _GroupMember) -> None:
    """Take a person out of a group, at once: from their next call, they reach nothing
    through it. The shares of their apps with it go, as only members share with it, and their
    tokens limited to it are revoked. The caller then settles the group, with `_settle`."""
    owned = select(_App.id).where(_App.owner_id == member.person_id)
    session.execute(
        delete(_GroupShare).where(
            _GroupShare.group_id == member.group_id, _GroupShare.app_id.in_(owned)
        )
    )
    tokens = select(_Token).where(
        _Token.person_id == member.person_id, _Token.group_id == member.group_id
    )
    for token in session.scalars(tokens).all():
        _revoke(session, token)
    session.delete(member)
    session.flush()


def _settle(session: Session, group: _Group) -> None:
    """Keep a group a person made managed once someone left it: with nobody left who
    accepted it, it is deleted, and with no manager, the member who accepted it first becomes
    one. One the embedding app made has no managers, and is left as it is."""
    if group.made_by_id is None:
        return
    accepted = session.scalars(
        select(_GroupMember)
        .where(_GroupMember.group_id == group.id, _GroupMember.accepted_at.is_not(None))
        .order_by(_GroupMember.accepted_at, _GroupMember.id)
    ).all()
    if not accepted:
        _delete_group(session, group)
    elif not any(one.manager for one in accepted):
        accepted[0].manager = True


def _delete_group(session: Session, group: _Group) -> None:
    """Delete a group: its members, invitations and shares go, the tokens limited to it are
    revoked, and the drafts its tokens started are no longer its."""
    for table in (_GroupShare, _GroupInvitation, _GroupMember):
        session.execute(delete(table).where(table.group_id == group.id))
    for token in session.scalars(select(_Token).where(_Token.group_id == group.id)).all():
        _revoke(session, token)
    session.execute(
        update(_App).where(_App.made_for_group_id == group.id).values(made_for_group_id=None)
    )
    session.delete(group)
    session.flush()


def _group_info(session: Session, group: _Group) -> GroupInfo:
    """The group as `GroupInfo` says, read in a few queries."""
    made_by = None
    if group.made_by_id is not None:
        made_by = session.scalar(select(_Person.login).where(_Person.id == group.made_by_id))
    members, waiting = [], []
    rows = session.execute(
        select(_GroupMember, _Person.login)
        .join(_Person, _Person.id == _GroupMember.person_id)
        .where(_GroupMember.group_id == group.id)
    )
    for member, login in rows:
        if member.accepted_at is not None:
            members.append(GroupMemberInfo(login, member.manager, member.accepted_at))
        else:
            # Shown by the email the manager typed, as an invitation is.
            waiting.append(WaitingMember(member.email or "", member.created_at))
    invited = session.scalars(select(_GroupInvitation).where(_GroupInvitation.group_id == group.id))
    waiting += [WaitingMember(one.email, one.created_at) for one in invited]
    owner = aliased(_Person)
    shares = [
        GroupShareInfo(login, name, share.role, share.created_at)
        for share, name, login in session.execute(
            select(_GroupShare, _App.name, owner.login)
            .join(_App, _App.id == _GroupShare.app_id)
            .join(owner, owner.id == _App.owner_id)
            .where(_GroupShare.group_id == group.id)
        )
    ]
    return GroupInfo(
        group.name,
        made_by,
        group.created_at,
        tuple(sorted(members, key=lambda one: one.login)),
        tuple(sorted(waiting, key=lambda one: one.email)),
        tuple(sorted(shares, key=lambda one: (one.login, one.name, one.role))),
    )


def _held(person_id: int, only_group: str | None = None) -> Subquery:
    """The `app_id`, `role` and `group_name` of each role the person holds: the one rule that
    grants access, which `_roles`, `_holds` and `Database.visible_apps` read. A role is theirs
    by their own membership, with no group, or by each group they accepted that the app is
    shared with under it, or with `only_group`, by that group alone."""
    through = (
        select(_GroupShare.app_id, _GroupShare.role, _Group.name.label("group_name"))
        .join(_Group, _Group.id == _GroupShare.group_id)
        .join(_GroupMember, _GroupMember.group_id == _GroupShare.group_id)
        .where(_GroupMember.person_id == person_id, _GroupMember.accepted_at.is_not(None))
    )
    if only_group is not None:
        return through.where(_Group.name == only_group).subquery()
    direct = select(
        _Membership.app_id, _Membership.role, cast(null(), String(39)).label("group_name")
    ).where(_Membership.person_id == person_id)
    return union_all(direct, through).subquery()


def _roles(
    session: Session, person_id: int, app: tuple[str, str] | None, only_group: str | None
) -> list[HeldRole]:
    """The roles the person holds, as `Database.roles` says, each once with where it comes
    from."""
    held = _held(person_id, only_group)
    query = (
        select(_App, _Person.login, held.c.role, held.c.group_name)
        .join(held, held.c.app_id == _App.id)
        .join(_Person, _App.owner_id == _Person.id)
    )
    if only_group is None:
        # The owner holds every role: a group shares nothing more with them.
        query = query.where(_App.owner_id != person_id)
    if app is not None:
        query = query.where(_Person.login == app[0], _App.name == app[1])
    apps: dict[int, AppInfo] = {}
    # Each role's sources: None for the person's own membership, else a group's name.
    sources: dict[tuple[int, str], set[str | None]] = {}
    for row, login, role, group in session.execute(query):
        apps.setdefault(row.id, _info(row, login))
        sources.setdefault((row.id, role), set()).add(group)
    roles = [
        HeldRole(apps[app_id], role, None in given, tuple(sorted(filter(None, given))))
        for (app_id, role), given in sources.items()
    ]
    # In Python, the same whatever the database's collation.
    return sorted(roles, key=lambda one: (one.app.login, one.app.name, one.role))


def _holds(
    session: Session, person_id: int, app_id: int, role: str | None, only_group: str | None = None
) -> bool:
    """Whether the person holds `role` in the app, or with None any role, as `_held` reads
    them."""
    held = _held(person_id, only_group)
    query = select(held.c.app_id).where(held.c.app_id == app_id)
    if role is not None:
        query = query.where(held.c.role == role)
    return session.scalar(query.limit(1)) is not None


def _membership(session: Session, person_id: int, app_id: int, role: str) -> _Membership | None:
    """The person's membership of one role of an app, if they hold it."""
    return session.scalar(
        select(_Membership).where(
            _Membership.person_id == person_id,
            _Membership.app_id == app_id,
            _Membership.role == role,
        )
    )


def _add_share(
    session: Session, person_id: int, app_id: int, email: str, role: str, now: datetime
) -> None:
    """A share to accept, with the email it was shared with, unless the person holds the role
    already. One that waits already keeps the email typed last."""
    waiting = session.scalar(
        select(_Share).where(
            _Share.person_id == person_id, _Share.app_id == app_id, _Share.role == role
        )
    )
    if waiting is not None:
        waiting.email = email
    elif _membership(session, person_id, app_id, role) is None:
        session.add(
            _Share(person_id=person_id, app_id=app_id, role=role, created_at=now, email=email)
        )


def _add_invitation(session: Session, app: _App, email: str, role: str, now: datetime) -> None:
    found = session.scalar(
        select(_Invitation).where(
            _Invitation.app_id == app.id,
            _Invitation.email == email,
            _Invitation.role == role,
        )
    )
    if found is None:
        session.add(_Invitation(app_id=app.id, email=email, role=role, created_at=now))


def new_webhook_id() -> str:
    """A new webhook's public id: random, so it tells nothing of the others."""
    return f"wh_{secrets.token_hex(8)}"


def _webhook_row(session: Session, login: str, name: str, webhook_id: str) -> _Webhook | None:
    return session.scalar(
        select(_Webhook)
        .join(_App, _Webhook.app_id == _App.id)
        .join(_Person, _App.owner_id == _Person.id)
        .where(_Person.login == login, _App.name == name, _Webhook.public_id == webhook_id)
    )


def _webhooks(session: Session, *where: Any) -> list[WebhookInfo]:
    rows = session.execute(
        select(_Webhook, _Person.login, _App.name)
        .join(_App, _Webhook.app_id == _App.id)
        .join(_Person, _App.owner_id == _Person.id)
        .where(_LIVE, *where)
        .order_by(_Person.login, _App.name, _Webhook.created_at, _Webhook.id)
    ).all()
    return [_webhook_info(row, login, name) for row, login, name in rows]


def _webhook_info(row: _Webhook, login: str, name: str) -> WebhookInfo:
    return WebhookInfo(
        row.public_id,
        login,
        name,
        row.role,
        row.url,
        row.generation,
        row.made_by,
        row.created_at,
        row.last_called_at,
        row.last_status,
        row.failing_since,
    )
