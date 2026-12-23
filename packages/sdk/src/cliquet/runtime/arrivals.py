"""How items arrive in the inbox, and how a kind's handler applies each as it does."""

import base64
import binascii
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cliquet import inbox as ib
from cliquet.context import Caller
from cliquet.errors import (
    AppError,
    AppFailed,
    Denied,
    Refused,
    SafeError,
    described,
    report,
    report_unexpected,
    with_article,
)
from cliquet.limits import MAX_INBOX_ADD, amount_text
from cliquet.outcomes import Changes, InvalidArguments, Refusal
from cliquet.tools import INBOX_ADD

from .answers import refusal_text
from .call_keys import CallKeys, Completing
from .given import sent_trailers
from .items import Items
from .served import ServedApp
from .writes import Write, Writes


@dataclass(frozen=True)
class Handling:
    """What a server tells the inbox of the handlers it runs as items are added: `held`, asked
    with the key of a new item of a kind with a handler, says why none may run now, such as the
    month's sandbox time used, and `failed` keeps the error of one that failed for the app's owner,
    with its id and its text and traceback, as a server's `keep_error` does."""

    held: Callable[[str], str | None] | None = None
    failed: Callable[[str, str], object] | None = None


# What an item is refused with past what one `add` brings.
INBOX_ADD_TOO_BIG = (
    "This item's files are {size:,} bytes in all, past the "
    f"{amount_text(MAX_INBOX_ADD)} one {INBOX_ADD} brings, since a message to Cliquet is at most "
    "4 MB: keep the larger files outside, and send links in the item's text."
)
# What an item is told when its kind's handler failed, as the app's code may fail, and why:
# every reader of the item reads it, so it holds nothing of the app's own text.
HANDLER_FAILED = "{handler} failed on this item: {why}."


class Arrivals:
    """The items added to the inbox of one app."""

    def __init__(self, app: ServedApp, items: Items, writes: Writes) -> None:
        self.app, self.items, self.writes = app, items, writes

    def add(
        self,
        caller: Caller,
        kind: object,
        source: object,
        id: object,
        subject: object = "",
        text: object = "",
        fields: object = None,
        files: Mapping[str, bytes] | Callable[[], Mapping[str, bytes]] | None = None,
        *,
        agent: str | None = None,
        capped: bool = True,
        handling: Handling | None = None,
    ) -> dict[str, Any]:
        """Keep an item in the inbox as it arrived, once per kind, `source` and `id`, as the
        caller, for a kind its role may add, or any for the app's owner. Answer its `key`, its
        `status` and whether it is `new`: a repeat answers the item kept, never its content,
        and changes nothing. A repeat is answered before anything but its kind, source and id
        is checked, so one that grew past a limit since is answered too. `files` are the
        files by name, or what reads them, called only for a new item.

        A new item of a kind with a handler is applied at once, under the same lock: the
        handler runs as the caller, with the item, and its change is checked and kept on HEAD
        as any other, carrying `agent`, the name of the caller's token. A kept change
        completes the item, with its commit. A refusal, the handler's or a role's that may
        not call it, stays on the item, which waits for an agent. `handler` says which, or is
        None when no handler ran. One that fails, as the app's code may, leaves its refusal
        on the item too (`_handle`), and `handling` keeps its error for the app's owner.
        When `handling` says why no handler may run now, such as the month's sandbox time
        used, the item keeps that as its refusal, and the handler doesn't run.

        Raises `Denied` for a kind the caller may not add to, the same for one the app lacks,
        `InvalidArguments` for arguments of the wrong form, and `Refused` past a limit: the
        inbox's, or `MAX_INBOX_ADD` of `files`, each name with its bytes. Without `capped`,
        only the inbox's: for the server's own page, whose files come in no message."""
        self.app.authorize(caller, None, "the inbox")
        spec = self.items.kind(caller, kind, "add")
        for word, value in {"source": source, "id": id}.items():
            if not isinstance(value, str):
                raise InvalidArguments(f"{word} must be a string.")
        assert isinstance(source, str) and isinstance(id, str)
        with self.app.locked() as now:
            kept = self.app.inbox.find(spec["name"], source, id)
            if kept is not None:
                status = self.items.status(kept.key, self.items.held(now))
                return {"key": kept.key, "status": status, "new": False, "handler": None}
            for word, value in {"subject": subject, "text": text}.items():
                if not isinstance(value, str):
                    raise InvalidArguments(f"{word} must be a string.")
            if fields is not None and not isinstance(fields, dict):
                raise InvalidArguments('fields must be a JSON object, such as {"status": "open"}.')
            given = dict((files if isinstance(files, Mapping) else files()) if files else {})
            size = sum(len(content) for content in given.values())
            if capped and size > MAX_INBOX_ADD:
                raise Refused(INBOX_ADD_TOO_BIG.format(size=size))
            assert isinstance(subject, str) and isinstance(text, str)
            applied = spec.get("handler") in self.app.declared.handlers
            if applied:
                # Before the item is kept: sent again, it is the new version's to apply.
                self.app.check_base(self.app.store.head())
            item, new = self.app.inbox.add(
                spec["name"], source, id, subject, text, fields or {}, given, caller, now
            )
            handled = None
            if new and applied:
                asked = None if handling is None else handling.held
                why = None if asked is None else asked(item.key)
                if why is not None:
                    handled = self._refused(item, why, now)
                else:
                    failed = None if handling is None else handling.failed
                    handled = self._handle(caller, item, spec["handler"], now, agent, failed)
            status = self.items.status(item.key, self.items.held(now))
            return {"key": item.key, "status": status, "new": new, "handler": handled}

    def add_tool(
        self,
        caller: Caller,
        arguments: Mapping[str, Any],
        agent: str | None,
        handling: Handling | None = None,
    ) -> dict[str, Any]:
        """`add` with the tool's checked `arguments`, its files each in base64, as a program or
        an agent's tool call gives them, and `handling`. Raises as `add` does."""
        return self.add(
            caller,
            arguments["kind"],
            arguments["source"],
            arguments["id"],
            arguments.get("subject", ""),
            arguments.get("text", ""),
            arguments.get("fields"),
            lambda: inbox_files(arguments.get("files")),
            agent=agent,
            handling=handling,
        )

    def _handle(
        self,
        caller: Caller,
        item: ib.Item,
        handler: str,
        now: datetime,
        agent: str | None,
        failed: Callable[[str, str], object] | None = None,
    ) -> dict[str, Any]:
        """Apply a new item with its kind's `handler`, as the caller, under the write lock, and
        answer whether its change was kept, with its commit, or why it was refused, which the
        item keeps. One that fails is refused so too, with `HANDLER_FAILED`: the item stays
        waiting for an agent, the server's log has what failed, and `failed` keeps it for the
        app's owner, as `Handling` says."""
        spec = self.app.declared.handlers[handler]
        try:
            self.app.authorize(caller, spec["roles"], f"the action {handler!r}")
        except Denied as error:
            return self._refused(item, f"Denied: {error}.", now)
        argument = next(iter(spec["input_schema"].get("properties", {})))
        arguments = {argument: self._handed(item)}

        def run(files: dict[str, bytes], at: datetime) -> Changes | Refusal:
            return self.app.engine.run_action(caller, at, handler, arguments, files)

        write = Write(
            caller,
            handler,
            run,
            arguments,
            sent_trailers(None, None, agent),
            # It completes the item it applies, whatever its arguments.
            keys=CallKeys(completing=Completing({}, items=(item.key,))),
        )
        try:
            outcome = self.writes.attempt(write, "HEAD", now)
        except Exception as error:  # the app's code, the sandbox or Cliquet itself failed
            told = _handler_failed(handler, item, error, failed)
            return self._refused(item, told, now)
        if isinstance(outcome, Refusal):
            return self._refused(item, refusal_text(outcome), now)
        return {"kept": True, "commit": outcome.commit, "refusal": None}

    def _refused(self, item: ib.Item, message: str, now: datetime) -> dict[str, Any]:
        """Keep why an item's handler was refused on it, and answer it as `_handle` does."""
        self.app.inbox.refused(item.key, message, now)
        return {"kept": False, "commit": None, "refusal": message}

    def _handed(self, item: ib.Item) -> dict[str, Any]:
        """An item as its kind's handler takes it, as `InboxItem`: added in the app's zone, as
        `ctx.now` is."""
        return {**item.plain(), "added": item.added.astimezone(self.app.zone).isoformat()}


def _handler_failed(
    handler: str, item: ib.Item, error: Exception, keep: Callable[[str, str], object] | None
) -> str:
    """`HANDLER_FAILED` for an `error` of `handler` on `item`: the type of what the app's
    code raised, or the sentence of a fault in Cliquet's own words, or else of a fault of
    Cliquet's own, each with the id the server's log has the whole error under, which `keep`
    keeps for the app's owner, with its text and traceback."""
    if isinstance(error, (SafeError, Refused, Denied)):
        return HANDLER_FAILED.format(handler=handler, why=str(error).rstrip().rstrip("."))
    text = f"{handler} failed on the inbox item {item.key}: {described(error)[1]}"
    if isinstance(error, AppFailed | AppError):
        error_id = report(error, text)
        kind = error.kind if isinstance(error, AppFailed) else None
        what = "its code failed" if kind is None else f"its code raised {with_article(kind)}"
    else:
        error_id = report_unexpected(error, text)
        what = "Cliquet failed"
    if keep is not None:
        keep(error_id, f"{text}\n\n{''.join(traceback.format_exception(error))}")
    return HANDLER_FAILED.format(handler=handler, why=f"{what}, logged as error {error_id}")


def inbox_files(files: object) -> dict[str, bytes]:
    """An item's files as `add` takes them, each name with its bytes in base64, decoded. Raises
    `InvalidArguments` for anything else."""
    if files is None:
        return {}
    told = 'files must map each file\'s name to its bytes in base64, such as {"a.pdf": "JVBE…"}.'
    if not isinstance(files, dict) or not all(
        isinstance(name, str) and isinstance(content, str) for name, content in files.items()
    ):
        raise InvalidArguments(told)
    try:
        return {name: base64.b64decode(content, validate=True) for name, content in files.items()}
    except binascii.Error:
        raise InvalidArguments(told) from None
