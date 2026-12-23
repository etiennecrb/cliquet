"""The server's database: the apps, the people and groups who reach them, their tokens, the
apps' webhooks and errors, and the owners' sandboxes.

Each module of this package keeps one of these, as the methods of a class, and `Database` is what
they make together. The tables stay inside the package: every method returns plain frozen
dataclasses, so nothing outside holds a database session.
"""

from .apps import APP_NAME
from .database import Database, open_database
from .errors import (
    ERROR_START,
    ERRORS_KEPT,
    ERRORS_KEPT_FOR,
    MAX_ERROR_TEXT,
    SAME_START_FOR,
    STARTS_KEPT,
)
from .infos import (
    AppInfo,
    ErrorInfo,
    Forgotten,
    GroupInfo,
    GroupShareInfo,
    HeldRole,
    PendingShare,
    PersonGroup,
    PersonInfo,
    Right,
    SandboxInfo,
    Shard,
    Shared,
    TokenInfo,
    TokenLimit,
    WaitingMember,
    WebhookInfo,
    may,
)
from .people import EMBED_ISSUER, LOGIN
from .refusals import (
    AccountDeleted,
    AppExists,
    EmailTaken,
    GroupRefused,
    LoginRefused,
    LoginTaken,
    MakerExpiring,
    MoveRefused,
    TokenExpired,
)
from .tables import MAX_WEBHOOK_STATUS, Base
from .webhooks import MAX_WEBHOOKS

__all__ = [
    "APP_NAME",
    "EMBED_ISSUER",
    "ERRORS_KEPT",
    "ERRORS_KEPT_FOR",
    "ERROR_START",
    "LOGIN",
    "MAX_ERROR_TEXT",
    "MAX_WEBHOOKS",
    "MAX_WEBHOOK_STATUS",
    "SAME_START_FOR",
    "STARTS_KEPT",
    "AccountDeleted",
    "AppExists",
    "AppInfo",
    "Base",
    "Database",
    "EmailTaken",
    "ErrorInfo",
    "Forgotten",
    "GroupInfo",
    "GroupRefused",
    "GroupShareInfo",
    "HeldRole",
    "LoginRefused",
    "LoginTaken",
    "MakerExpiring",
    "MoveRefused",
    "PendingShare",
    "PersonGroup",
    "PersonInfo",
    "Right",
    "SandboxInfo",
    "Shard",
    "Shared",
    "TokenExpired",
    "TokenInfo",
    "TokenLimit",
    "WaitingMember",
    "WebhookInfo",
    "may",
    "open_database",
]
