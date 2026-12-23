"""What callers give the runtime with a call, checked before anything runs."""

import re
from contextlib import suppress
from datetime import datetime

from cliquet.commits import AGENT, REMARK, REQUEST
from cliquet.outcomes import InvalidArguments
from cliquet.store import FULL_ID
from cliquet.tools import (
    CLAIMS,
    CLIQUET,
    DATA_VERSION,
    MAX_REMARK,
    REQUEST_ID,
    TAKE_CLAIM,
    UNCHANGED,
)
from cliquet.tools import REMARK as REMARK_ARGUMENT

_REQUEST_ID = re.compile(r"[A-Za-z0-9._:/+=-]{1,200}")


def parse_time(since: object) -> datetime:
    """A caller's time: ISO 8601 with its zone. Raises `InvalidArguments` otherwise, saying
    that a version of the data does too.

    It is parsed here, so a caller's text never reaches git.
    """
    when = None
    if isinstance(since, str):
        with suppress(ValueError):
            when = datetime.fromisoformat(since)
    if when is None:
        raise InvalidArguments(
            "since must be a time in ISO 8601 with its zone, such as 2026-11-01T00:00:00+01:00, "
            f"or the {DATA_VERSION} of an answer from this app"
        )
    if when.tzinfo is None:
        raise InvalidArguments(
            "since must be a time with its zone, such as 2026-11-01T00:00:00+01:00 or "
            "2026-11-01T00:00:00Z"
        )
    return when


def expected_version(given: object) -> str | None:
    """A caller's `if_unchanged_since`, or None when there is none: left out, or empty,
    as a client may send an argument it has no value for. Raises `InvalidArguments` unless it
    has the form of a version."""
    if given is None or given == "":
        return None
    if not isinstance(given, str) or not FULL_ID.fullmatch(given):
        raise InvalidArguments(
            f"{UNCHANGED} must be the {DATA_VERSION} of a query's answer, a commit's id of 40 "
            "lower-case hexadecimal characters: call the query again and pass the one it gives"
        )
    return given


def sent_trailers(request_id: object, remark: object, agent: str | None) -> dict[str, str]:
    """The trailers a write keeps of what its caller sent: its request id, its remark and the
    agent that made it. Raises `InvalidArguments` for a request id or a remark of the wrong
    form."""
    trailers = {}
    if request_id is not None:
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise InvalidArguments(
                f"{REQUEST_ID} must be 1 to 200 letters, digits or . _ : / + = -"
            )
        trailers[REQUEST] = request_id
    kept = _remark(remark)
    if kept is not None:
        trailers[REMARK] = kept
    if agent:
        trailers[AGENT] = agent
    return trailers


def checked_limit(limit: object, most: int) -> int:
    """How many items of a list a caller asks for. Raises `InvalidArguments` for anything but
    a whole number from 1 to `most`."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= most:
        raise InvalidArguments(f"limit must be a whole number from 1 to {most}.")
    return limit


def claim_ids(claims: object) -> frozenset[str]:
    """The ids of the claims given to a program or a call: none for None. Raises
    `InvalidArguments` for anything but a list of ids."""
    if claims is None:
        return frozenset()
    if not isinstance(claims, list) or not all(isinstance(one, str) and one for one in claims):
        raise InvalidArguments(
            f'{CLAIMS} must be a list of the ids {CLIQUET}.{TAKE_CLAIM} gave, such as ["c-…"].'
        )
    return frozenset(claims)


def _remark(remark: object) -> str | None:
    """A caller's remark as its commit keeps it, or None when there is none. Raises
    `InvalidArguments` unless it is one line of at most `MAX_REMARK` characters."""
    if remark is None:
        return None
    if not isinstance(remark, str):
        raise InvalidArguments(f"{REMARK_ARGUMENT} must be a string: one line on why")
    text = remark.strip()
    if len(text) > MAX_REMARK or not text.isprintable():
        raise InvalidArguments(
            f"{REMARK_ARGUMENT} must be one line of at most {MAX_REMARK} characters: say why "
            "the change is made, and leave the data out"
        )
    return text or None
