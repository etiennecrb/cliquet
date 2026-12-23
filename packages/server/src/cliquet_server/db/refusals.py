"""What the database refuses, each in a sentence that says why, and what to do."""

from datetime import datetime

from cliquet_server import tokens as api_tokens

from .infos import PersonInfo, TokenLimit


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


class MoveRefused(Exception):
    """An app that can't move to another account, in a sentence that says why and what to do."""


class Raced(Exception):
    """Another request made or removed what this one had looked for: it starts again."""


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
    `token_words.maker_expiring` says it, with where to make another."""

    def __init__(self, at: datetime) -> None:
        super().__init__(f"the token expires on {api_tokens.expiry(at)}")
        self.at = at


def account_deleted(login: str) -> AccountDeleted:
    """Why a deleted account's login is refused, and what to do."""
    return AccountDeleted(
        f"The account {login} was deleted, and its login is kept so that nobody takes it: "
        "use another login."
    )
