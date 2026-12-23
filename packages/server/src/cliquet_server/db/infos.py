"""What the database tells: plain frozen dataclasses, never a row, so that nothing outside this
package holds a database session."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Literal

from cliquet_server import tokens as api_tokens


@dataclass(frozen=True)
class AppInfo:
    """An app, published or still a draft, and how its tile looks."""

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
    """A person: who the sign-in provider says they are, and what they may do here."""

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
    """One role of an app, and a person who holds it by a share they accepted."""

    person: PersonInfo
    role: str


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


@dataclass(frozen=True)
class WaitingShare:
    """A share of an app that its person hasn't accepted yet: the email the owner shared it
    with, the only thing the owner may see of it, and the person it waits for."""

    email: str
    person: PersonInfo
    role: str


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
        return api_tokens.expired(self.expires_at, now)


@dataclass(frozen=True)
class InvitationInfo:
    """A role of an app shared with an email no account has yet: its first sign-in claims it."""

    email: str
    role: str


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
