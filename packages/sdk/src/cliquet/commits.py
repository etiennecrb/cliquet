"""What a commit of an app's data says: who made the change, with which action, and all else
the app's history tells of it, each a trailer of the commit's message.

`change_message` writes the message of a change, and `read_log` reads git's log back as the
history's entries. Trailers are a stored format: those of every repository must still read.
"""

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice, takewhile
from typing import Any

from cliquet.context import Caller
from cliquet.tools import PUBLISH, REVERT_ACTION

# Every trailer Cliquet writes starts with `App-`, a name no rename of the product changes.
ACTION = "App-Action"
CALLER = "App-Caller"
ROLE = "App-Role"
REVERTS = "App-Reverts"
# The label an undo is stored under, with its `App-Reverts` trailer, as Cliquet always wrote
# it. It reads as `tools.REVERT_ACTION`.
UNDO = "revert"
# The blob of `app.py` that made the change.
CODE = "App-Code"
REQUEST = "App-Request"
TRANSACTION = "App-Transaction"
# A line the caller wrote to be kept with the change: the one thing of a call's that is kept on
# purpose.
REMARK = "App-Remark"
# The trailer of a commit that publishes a new version of the app, as the server writes it.
# It reads as `tools.PUBLISH`, whatever its label.
VERSION = "App-Version"
# The trailer of a publish that restores an earlier version, as the server writes it: the
# commit that first published the version it restores.
RESTORES = "App-Restores"
# The name of the API token that made a change, as it was then: its person's own words, read
# only by that person and the app's owner.
AGENT = "App-Agent"
# The action calls of a kept program, in order, as JSON on one line with no space (`calls_value`).
CALLS = "App-Calls"
# The claims a change was made under, by their ids, joined by ", ": a commit holds one value per
# trailer.
CLAIM = "App-Claim"
# A key a kept change completed, such as `investigation:r-12`: one trailer per key, so a value
# is never split.
COMPLETED = "App-Completed"
# An effect a kept change asked for, as compact JSON on one line (`effect_value`): one trailer
# per effect, so a value is never split.
EFFECT = "App-Effect"
# The key of an effect a kept undo freed, so it may be asked again, as compact JSON on one line:
# one trailer per key.
EFFECT_FREED = "App-Effect-Freed"
# Each trailer's name before Sundry was renamed Cliquet. History written then still reads:
# every trailer is read under both names.
_FORMERLY = {CODE: "Sundry-App"}
_TRAILERS = (
    ACTION,
    CALLER,
    ROLE,
    REVERTS,
    CODE,
    REQUEST,
    TRANSACTION,
    REMARK,
    VERSION,
    RESTORES,
    AGENT,
    CALLS,
    CLAIM,
    COMPLETED,
    EFFECT,
    EFFECT_FREED,
)
# The trailers a commit may hold more than once, each value on a line of its own: a key may
# hold a comma, never a line break (`trailer_value`).
_REPEATED = frozenset({COMPLETED, EFFECT, EFFECT_FREED})


@dataclass(frozen=True)
class Entry:
    """One commit that changed the data."""

    commit: str
    time: str
    subject: str
    action: str | None
    caller: str | None
    role: str | None
    reverts: str | None
    app: str | None
    request: str | None
    files: list[str]
    transaction: str | None = None
    remark: str | None = None
    # The version a publish made live: only Cliquet's own publish has one.
    version: str | None = None
    # The publish whose version a publish restores, if it restores one.
    restores: str | None = None
    agent: str | None = None
    # A kept program's action calls, in order: each `{"action": name, "arguments": {...}}`,
    # its arguments None once they were too long to keep. None for any other change.
    calls: list[dict[str, Any]] | None = None
    # The ids of the claims it was made under, joined by ", ", if any.
    claim: str | None = None
    # The keys it completed, such as `investigation:r-12`, if any.
    completed: list[str] | None = None
    # The effects it asked for, each `{"key", "effect", "arguments"}`, if any.
    effects: list[dict[str, Any]] | None = None
    # The keys of the effects an undo freed, so they may be asked again, if any.
    freed: list[str] | None = None


# The fields of an entry that `history` never answers: the blob of the code that checked it,
# kept in git, and the effects it asked for and freed, which are `cliquet.effects`' to list.
HIDDEN_FIELDS = ("app", "effects", "freed")


@dataclass(frozen=True)
class Marks:
    """What a change does to keys, as its commit says it, which counts once it is kept on HEAD:
    those it completes, the effects it asks for, each `{"key", "effect", "arguments"}`, and the
    keys its undos free, each with the commit that asked for it."""

    completed: list[str] = field(default_factory=list)
    asked: list[dict[str, Any]] = field(default_factory=list)
    freed: dict[str, str] = field(default_factory=dict)


def change_message(label: str, caller: Caller, trailers: dict[str, str], marks: Marks) -> str:
    """The message of a change's commit: its label, then its trailers, with an `App-Completed`
    for each key it completes, an `App-Effect` for each effect it asks for, and an
    `App-Effect-Freed` for each key it frees."""
    lines = {ACTION: label, CALLER: caller.id}
    if caller.role is not None:
        lines[ROLE] = caller.role
    lines.update(trailers)
    return commit_message(
        label,
        *lines.items(),
        *((COMPLETED, key) for key in marks.completed),
        *(
            (EFFECT, effect_value(one["key"], one["effect"], one["arguments"]))
            for one in marks.asked
        ),
        *((EFFECT_FREED, freed_value(key)) for key in marks.freed),
    )


def commit_message(subject: str, *trailers: tuple[str, str]) -> str:
    """A commit's message: its subject, then its trailers, each on a line."""
    lines = "\n".join(f"{key}: {trailer_value(value)}" for key, value in trailers)
    return f"{subject}\n\n{lines}\n"


def trailer_value(value: str) -> str:
    """A value as a commit's trailer holds it: on one line, with single spaces."""
    return " ".join(value.split())


def json_value(value: Any, *, sort_keys: bool = False) -> str:
    """A JSON value as a commit's trailer holds it: on one line, every space escaped, so a
    trailer's single spaces leave it as it is."""
    text = json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=sort_keys)
    # With these separators, a space can only be inside a string, where it is never part of
    # an escape: `\u0020` reads as the same space.
    return text.replace(" ", "\\u0020")


def calls_value(calls: list[dict[str, Any]]) -> str:
    """A program's calls as its commit's `App-Calls` trailer holds them."""
    return json_value(calls, sort_keys=True)


def effect_value(key: str, effect: str, arguments: dict[str, Any]) -> str:
    """An effect as its `App-Effect` trailer holds it: its key, its name and its arguments."""
    return json_value({"key": key, "effect": effect, "arguments": arguments})


def freed_value(key: str) -> str:
    """A freed effect's key as its `App-Effect-Freed` trailer holds it."""
    return json_value({"key": key})


def _names(key: str) -> tuple[str, str]:
    """The trailer `key`'s name, and its name from before the rename to Cliquet."""
    return key, _FORMERLY.get(key, "Sundry-" + key.removeprefix("App-"))


def trailer_format(key: str, separator: str | None = None) -> str:
    """The `git log` format of the trailer `key`'s values, under either name: several joined
    by `separator`, a `git log` format such as `%x2C`."""
    spec = "valueonly" if separator is None else f"valueonly,separator={separator}"
    return "".join(f"%(trailers:key={name},{spec})" for name in _names(key))


def trailer_line(key: str) -> str:
    """An extended regular expression for the start of the trailer `key`'s line."""
    return "^({}|{}): ".format(*_names(key))


def key_mention(key: str) -> str:
    """What an `App-Effect` or `App-Effect-Freed` trailer of `key` holds of it, to find the
    commits that name it."""
    return f'"key":{json_value(key)}'


# The fields `read_log` reads of a commit: its id, its committer date, the one `GitStore.at`
# reads, its subject, then each trailer's values.
_FIELDS = [
    "%H",
    "%cI",
    "%s",
    *(trailer_format(key, "%x0A" if key in _REPEATED else "%x2C") for key in _TRAILERS),
]
# What `git log` is asked for them, with the names of the files changed. `-z` gives each name
# as it is, where git would quote one with an accent.
LOG_OPTIONS = ("-z", f"--format=%x00{'%x00'.join(_FIELDS)}", "--name-only")


def read_log(out: str, file: Callable[[str], str]) -> list[Entry]:
    """The commits in the output of `git log` with `LOG_OPTIONS`: `file` gives the name of a
    data file from its path in the repository."""
    entries = []
    for (commit, time, subject, *found), paths in _logged(out):
        trailers = dict(zip(_TRAILERS, found, strict=True))
        one = {key: value.strip() or None for key, value in trailers.items()}
        entries.append(
            Entry(
                commit=commit,
                # Git 2.56 writes UTC as Z, and 2.43 as +00:00: answer in one form.
                time=datetime.fromisoformat(time).isoformat(),
                subject=subject,
                action=_action(one),
                caller=one[CALLER],
                role=one[ROLE],
                reverts=one[REVERTS],
                app=one[CODE],
                request=one[REQUEST],
                files=[file(path) for path in paths],
                transaction=one[TRANSACTION],
                remark=one[REMARK],
                version=one[VERSION],
                restores=one[RESTORES],
                agent=one[AGENT],
                calls=_calls(trailers[CALLS]),
                claim=one[CLAIM],
                completed=_completed(trailers[COMPLETED]),
                effects=_effects(trailers[EFFECT]),
                freed=_freed(trailers[EFFECT_FREED]),
            )
        )
    return entries


def _logged(out: str) -> Iterator[tuple[list[str], list[str]]]:
    """Each commit in that output: its fields, then the paths of the files it changed. A NUL
    ends each, which none of them can hold, whatever another tool committed. An empty one comes
    before each commit, as no file has an empty name."""
    pieces = iter(out.split("\0"))
    next(pieces)
    while found := list(islice(pieces, len(_FIELDS))):
        paths = list(takewhile(bool, pieces))
        if paths:
            # Git writes a line break between the fields and the names.
            paths[0] = paths[0].removeprefix("\n")
        yield found, paths


def _action(trailers: Mapping[str, str | None]) -> str | None:
    """A commit's action. An undo reads as `REVERT_ACTION` and a publish as `PUBLISH`,
    whatever their label: only an undo has `App-Reverts`, and only a publish `App-Version`,
    which tell them from an app's own action named `revert` or `publish`."""
    if trailers[REVERTS] is not None:
        return REVERT_ACTION
    return PUBLISH if trailers[VERSION] is not None else trailers[ACTION]


def _calls(value: str) -> list[dict[str, Any]] | None:
    """The calls an `App-Calls` trailer holds, or None when there is none, or it isn't a
    list of calls."""
    if not value.strip():
        return None
    try:
        calls = json.loads(value)
    except ValueError:
        return None
    if not isinstance(calls, list) or not all(isinstance(call, dict) for call in calls):
        return None
    return calls


def _json_lines(value: str) -> list[dict[str, Any]]:
    """The JSON objects of a repeated trailer's lines, leaving out any that isn't one."""
    found = []
    for line in value.split("\n"):
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("key"), str):
            found.append(parsed)
    return found


def _completed(value: str) -> list[str] | None:
    """The keys an `App-Completed` trailer holds, or None when there are none."""
    return [key for key in value.split("\n") if key.strip()] or None


def _effects(value: str) -> list[dict[str, Any]] | None:
    """The effects an `App-Effect` trailer holds, or None when there are none."""
    found = [
        {"key": one["key"], "effect": one["effect"], "arguments": one["arguments"]}
        for one in _json_lines(value)
        if isinstance(one.get("effect"), str) and isinstance(one.get("arguments"), dict)
    ]
    return found or None


def _freed(value: str) -> list[str] | None:
    """The keys an `App-Effect-Freed` trailer holds, or None when there are none."""
    return [one["key"] for one in _json_lines(value)] or None
