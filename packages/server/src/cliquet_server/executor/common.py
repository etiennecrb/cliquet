"""What the executors share: a sandbox's owner, its token and its record, whose owner may delete
their account meanwhile, what the clients of Docker's and Sprites' APIs answer with, and when
files are sent again."""

import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from cliquet_server.db import LOGIN, AccountDeleted, Shard

from .errors import OwnerGone

_log = logging.getLogger(__name__)

# How long to wait, in seconds, before each new try to send files that were answered with a 502.
RESEND_DELAYS = (1.0, 4.0)


@dataclass(frozen=True)
class ExecResult:
    """What a command run in a sandbox printed, and the code it exited with."""

    code: int
    stdout: str
    stderr: str


def owned(owner: str) -> str:
    """An owner's login, checked before it names a sandbox or a folder: a login is never a
    path. Raises `ValueError`."""
    if not LOGIN.fullmatch(owner):
        raise ValueError(f"{owner!r} is not a login")
    return owner


# Why a sandbox set up while its owner's account was deleted is gone.
DELETED = "the owner's account was deleted, so the sandbox set up for it was destroyed"


def save_or_destroy(
    save: Callable[[], Shard | None], destroy: Callable[[], None], owner: str | None = None
) -> Shard:
    """Keep the record of a sandbox just set up or woken with `save`, and return it as kept.

    When an account was deleted meanwhile, `destroy` what was set up and raise `OwnerGone`:
    `save` raised `AccountDeleted`, or found the record gone with its last owner's account.
    When it no longer has `owner`, whose account was deleted while others stay on it, that is
    said too, and nothing destroyed. Expects the owner's lock, or the sandbox's."""
    try:
        saved = save()
    except AccountDeleted:
        saved = None
    if saved is not None and (owner is None or saved.owner_id(owner) is not None):
        return saved
    if saved is None or not saved.owners:
        destroy()
    raise OwnerGone(DELETED)


def call_of(response: httpx.Response) -> str:
    """The call that a response answers, as an error names it: its method and its path."""
    return f"{response.request.method} {response.request.url.path}"


def wait_to_resend(status: int, tried: int, call: str) -> bool:
    """Wait before `call`, which sent files and was answered with `status`, is made again, and
    say whether to. Only after a 502, which Sprites answers when it loses a Sprite for a moment,
    and not once `tried`, the tries before this one, used every wait.

    Files are safe to send twice: each is written as it was, and a version already built is
    answered from its build. A command, or a call of an app, isn't sent again: it may have run."""
    if status != 502 or tried >= len(RESEND_DELAYS):
        return False
    _log.warning("%s was answered 502, and is sent again in %g s", call, RESEND_DELAYS[tried])
    time.sleep(RESEND_DELAYS[tried])
    return True


def new_sandbox_token() -> str:
    """A new token, which a sandbox asks of every call."""
    return secrets.token_hex(24)
