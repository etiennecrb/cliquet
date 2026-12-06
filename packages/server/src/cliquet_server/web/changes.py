"""An app's history in the console, for its owner only: which changes it lists, how each reads,
and what the page of one change shows, its diff included.

The History tab, the overview's last change and the change page all read it here, so they
list the same changes: every commit of the live history that changed the data. That holds a
publish whose migration changed the data, and the first publish, which brought it. A publish
that changed no data isn't one: the history of the data never holds it.
"""

import json
from datetime import datetime
from typing import Any

from cliquet.context import Caller
from cliquet.store import Entry, GitStore
from cliquet_server.apps import Live
from cliquet_server.db import PersonInfo
from cliquet_server.diffs import COMMIT, MAX_LINES, change_entry, csv_table, read_diff
from cliquet_server.repos import AppRepo, is_publish, remark_of

from .common import readable_size, readable_time

# How a publish reads, as a title and a detail. The first is the repository's first commit.
# Once an app is live, a publish changes the data only through its migration, so any later one
# changed it that way.
_FIRST = ("Published the first version", "It brought the data.")
_NEW = ("Published a new version", "Its migration changed the data.")
# A restore changes the data only when it put back the data from before a migration.
_RESTORED = (
    "Restored an earlier version",
    "It put back the data from before the publishes it undid.",
)


def latest_changes(live: Live, owner: PersonInfo, limit: int) -> list[dict[str, Any]]:
    """The app's latest changes, newest first, as the console lists them to its owner, who sees
    every change."""
    store = live.runtime.store
    history = live.runtime.history(owner_caller(live, owner), limit=limit)
    return [_row(store, entry) for entry in history]


def changes_since(live: Live, owner: PersonInfo, since: datetime, most: int) -> dict[str, Any]:
    """How many changes the app's owner sees made since `since` by calls, not by publishes,
    counted up to `most`, and, while that many weren't passed (`more`), how many were made
    with a token or without one: by a person, through a screen or their own assistant. It
    reads git, not the rows: at most `most` commits and one more, publishes included, so a
    week of more than that many says `more`."""
    history = live.runtime.history(
        owner_caller(live, owner), limit=most + 1, since=since.isoformat()
    )
    calls = [entry for entry in history if not is_publish(entry)]
    if len(history) > most:
        return {"count": min(len(calls), most), "more": True}
    tokens = sum(1 for entry in calls if entry.agent)
    return {"count": len(calls), "more": False, "tokens": tokens, "people": len(calls) - tokens}


def owner_caller(live: Live, owner: PersonInfo) -> Caller:
    """The app's owner as the history's caller: they hold every role, and see every change."""
    roles = list(live.runtime.manifest["roles"])
    return Caller(owner.login, roles[0] if roles else None)


def last_change(repo: AppRepo, caller: str | None) -> dict[str, Any] | None:
    """The app's latest change, as the console lists it, read from its repository, so it
    starts nothing: any change for its owner, with `caller` None, else only the caller's own,
    as the history built-in shows a member. None when there is none."""
    if not repo.exists():
        return None
    store = repo.data_store()
    entries = store.log(limit=1, caller=caller)
    return _row(store, entries[0]) if entries else None


def change_page(live: Live, commit: str) -> dict[str, Any] | None:
    """What the page of one change shows, or None when the app's history lists no such change."""
    store = live.runtime.store
    entry = change_entry(store, commit)
    if entry is None:
        return None
    files = read_diff(store, commit)
    for file in files:
        file.table = csv_table(store, file)
    undone = entry.reverts if entry.reverts and COMMIT.fullmatch(entry.reverts) else ""
    return {
        "entry": {**_row(store, entry), "reverts": undone},
        "files": files,
        "left_out": sum(file.left_out for file in files),
        "max_lines": MAX_LINES,
        "size": readable_size,
    }


def _row(store: GitStore, entry: Entry) -> dict[str, Any]:
    """One change, as the console shows it. A publish is told by its trailer, never by its
    label, so an app's own action named `publish` reads as any other action. Its note is its
    remark. A program's change lists the actions it called, in order, each with its arguments
    as compact JSON."""
    publish = None
    if is_publish(entry):
        if entry.restores is not None:
            title, detail = _RESTORED
        else:
            title, detail = _FIRST if store.parent(entry.commit) is None else _NEW
        publish = {"title": title, "detail": detail}
    return {
        "commit": entry.commit,
        "time": entry.time,
        "when": readable_time(entry.time),
        "caller": entry.caller or "",
        "role": entry.role,
        "agent": entry.agent or "",
        "action": entry.action or "",
        "publish": publish,
        "remark": remark_of(entry) or "",
        "files": ", ".join(entry.files),
        "calls": [_call(call) for call in entry.calls or []],
    }


def _call(call: dict[str, Any]) -> dict[str, str]:
    """One action a program called, as a change shows it: its name, and its arguments."""
    arguments = json.dumps(call.get("arguments") or {}, ensure_ascii=False, separators=(", ", ": "))
    return {"action": str(call.get("action", "")), "arguments": arguments}


def versions(repo: AppRepo, limit: int) -> list[dict[str, Any]]:
    """The app's latest publishes, newest first, as the History tab lists them: the first is
    the live version, and each other one may be restored."""
    rows = []
    for number, one in enumerate(repo.publishes(limit=limit)):
        rows.append(
            {
                "commit": one.commit,
                "short": one.commit[:7],
                "when": readable_time(one.time),
                "caller": one.login,
                "note": one.note,
                "version": one.version,
                "restores": one.restores[:7] if one.restores else "",
                "live": number == 0,
            }
        )
    return rows
