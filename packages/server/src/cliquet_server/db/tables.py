"""The tables, as the code reads and writes them: a row never leaves this package. `migrations`
makes them, and changes them, one revision after another."""

from datetime import UTC, datetime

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
    text,
)
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from cliquet.manifest import MAX_TITLE
from cliquet_server import tokens as api_tokens

# The longest address a webhook may call.
MAX_WEBHOOK_URL = 2000
# The longest status a webhook keeps of its last call, such as `200` or `timeout`.
MAX_WEBHOOK_STATUS = 200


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


class Base(DeclarativeBase):
    """What every table is declared from."""


class Person(Base):
    """An account, or what is left of a deleted one: its login, which nobody takes again."""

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


class App(Base):
    """An app, published or still a draft, by its owner and name."""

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
    look: Mapped[AppLook | None] = relationship(lazy="joined", cascade="all, delete-orphan")
    titled: Mapped[AppTitle | None] = relationship(lazy="joined", cascade="all, delete-orphan")


class AppLook(Base):
    """How an app's tile looks, from its manifest at publish. An app published before it was
    kept has no row, and gets one when it next starts."""

    __tablename__ = "app_looks"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    accent: Mapped[str | None] = mapped_column(String(7))
    icon: Mapped[str | None] = mapped_column(String(64))


class AppTitle(Base):
    """An app's name as people read it, from its manifest at publish. An app without a row
    reads as its name."""

    __tablename__ = "app_titles"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    title: Mapped[str] = mapped_column(String(MAX_TITLE))


class Sandbox(Base):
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


class SandboxOwner(Base):
    """The sandbox each owner is assigned to: one each, which several owners may share, each
    in a seat of their own. A sandbox has as many seats as owners may share it, so that two
    processes that assign owners at once never fill one beyond that."""

    __tablename__ = "sandbox_owners"
    # Also how a sandbox's owners are found.
    __table_args__ = (UniqueConstraint("sandbox_id", "seat"),)

    owner_id: Mapped[int] = mapped_column(ForeignKey("people.id"), primary_key=True)
    sandbox_id: Mapped[int] = mapped_column(ForeignKey("sandboxes.id"))
    seat: Mapped[int] = mapped_column(Integer)


class Membership(Base):
    """A role of an app that a person holds, by a share they accepted."""

    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("person_id", "app_id", "role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"))
    role: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class Share(Base):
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


class Token(Base):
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


class TokenApp(Base):
    """One app a limited token works for, and its one role there."""

    __tablename__ = "token_limits"

    token_id: Mapped[int] = mapped_column(ForeignKey("tokens.id"), primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(40))


class AppRoles(Base):
    """The roles an app's live version declares, in its order, as kept before its whole manifest
    was: read only, for an app not published or started since."""

    __tablename__ = "app_roles"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    roles: Mapped[str] = mapped_column(Text)


class AppManifest(Base):
    """The whole manifest of an app's live version, as JSON, kept at each publish and start: so
    the builder says what a new version changes with the live one not running."""

    __tablename__ = "app_manifests"

    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"), primary_key=True)
    manifest: Mapped[str] = mapped_column(Text)


class Invitation(Base):
    """A role of an app shared with an email no account has yet."""

    __tablename__ = "invitations"
    __table_args__ = (UniqueConstraint("app_id", "email", "role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id"))
    email: Mapped[str] = mapped_column(String(320))
    role: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class Group(Base):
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


class GroupMember(Base):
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


class GroupInvitation(Base):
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


class GroupShare(Base):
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


class AppError(Base):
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


class SandboxTime(Base):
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


class Webhook(Base):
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
LIVE = Person.deleted_at.is_(None)
