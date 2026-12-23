"""Cliquet's built-ins called on their own, as `ask_for_file`, the one that is a tool, and as
the server's pages call them: what each does with its arguments, and how it words its answer.

`tools.BUILT_IN` says what each takes, and who gets it. A program calls them too, as functions
of `cliquet`: the runtime answers those itself, with a value (`runtime.program_calls`).
"""

from collections.abc import Callable
from typing import Any

import mcp_types as types

from cliquet import effects as fx
from cliquet import programs, results, tools
from cliquet import transactions as tx
from cliquet.context import Caller
from cliquet.errors import Refused
from cliquet.functions import NAME
from cliquet.inputs import Inputs
from cliquet.limits import MAX_FILE_ARGUMENT, size_text
from cliquet.outcomes import WrongArguments
from cliquet.runtime import NO_FILES, Committed, Handling, InvalidArguments, Runtime
from cliquet.tools import (
    CHANGES_SINCE,
    CLAIM_ID,
    CLIQUET,
    DATA_VERSION,
    EXECUTE,
    REMARK,
    REQUEST_ID,
    STEPS,
    TRANSACTION,
)

# A built-in tool's answer: the method its `handler` names, given the checked arguments.
type _Handler = Callable[[dict[str, Any], str | None], types.CallToolResult]


# What a reference's answer says of it: what the person sees, and how long it lasts.
REFERENCE_WORKS = (
    f"The file is at most {size_text(MAX_FILE_ARGUMENT)}. The reference works once, for you "
    "alone, and is used up once a program's change is kept: a program that keeps nothing leaves "
    "it for the next one. It ends an hour after the file came, or an hour after now if no file "
    "came."
)


class BuiltIns:
    """The built-ins one caller of an app gets: `tools`, by name.

    Each is answered by the method its `handler` names, which gets its arguments, checked and
    without the nulls, and the transaction it is called in: None outside one, or for the
    transactions' own."""

    def __init__(
        self,
        runtime: Runtime,
        caller: Caller,
        access: tools.Access,
        *,
        agent: str | None,
        files: Inputs | None,
        handling: Handling,
    ) -> None:
        """Answer `caller`, who has this `access` to the app `runtime` serves. `agent` and
        `files` are as the server has them (`AppServer`), and `handling` is what it tells the
        inbox of a kind's handler."""
        self.runtime, self.caller, self.agent, self.files = runtime, caller, agent, files
        self.tools = {tool.name: tool for tool in tools.built_ins(access)}
        self._access, self._handling = access, handling
        self._queries = access.queries
        self._file_arguments = tools.file_actions(access)

    def run(
        self, name: str, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult | None:
        """Run one of them: None when the caller doesn't get it."""
        tool = self.tools.get(name)
        if tool is None:
            return None
        # Only what the tool takes: a stale `transaction` mustn't change the live data.
        problem = tool.problem(self._access, arguments)
        if problem is not None:
            raise WrongArguments(problem)
        given = {key: value for key, value in arguments.items() if value is not None}
        handler: _Handler = getattr(self, tool.handler)
        return handler(given, transaction)

    def _history(self, arguments: dict[str, Any], transaction: str | None) -> types.CallToolResult:
        limit = arguments.get("limit", tools.HISTORY_LIMIT)
        since = arguments.get("since")
        return results.changes(self.runtime.history(self.caller, limit, since, transaction))

    def _changes_since(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        query, since = arguments["query"], arguments["since"]
        given = arguments.get("arguments", {})
        changes = self.runtime.changes_since(self.caller, query, given, since, transaction)
        return results.as_json(changes, changes)

    def _revert(self, arguments: dict[str, Any], transaction: str | None) -> types.CallToolResult:
        request_id, remark = arguments.get(REQUEST_ID), arguments.get(REMARK)
        outcome = self.runtime.revert(
            self.caller, arguments["commit"], request_id, transaction, remark, self.agent
        )
        return results.outcome(outcome, has_result=False)

    def _ask_for_file(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        action = arguments["action"]
        argument = self._file_arguments.get(action)
        if argument is None:
            raise InvalidArguments(
                f"{action} takes no file. The actions that do: "
                f"{tools.listed(list(self._file_arguments))}."
            )
        if arguments.get("argument", argument) != argument:
            raise InvalidArguments(f"{action}'s file argument is {argument}, its only one.")
        if self.files is None:
            raise Refused(NO_FILES)
        asked = self.files.ask(self.caller.id, action, argument)
        # With no link, the person's own assistant asked, to show its upload panel.
        link = (
            ""
            if asked.link is None
            else f"Give the person this link, where they upload the file: {asked.link}\n\n"
        )
        text = (
            f"{link}Once they say it is uploaded, call `{NAME}.{action}(...)` in a program with "
            f'{EXECUTE}, giving {argument}="{asked.reference}". {REFERENCE_WORKS}'
        )
        structured = {
            "reference": asked.reference,
            "link": asked.link,
            "action": action,
            "argument": argument,
            "limit": MAX_FILE_ARGUMENT,
            "expires": asked.expires.isoformat(),
        }
        return types.CallToolResult(content=results.content(text), structured_content=structured)

    def _begin(self, arguments: dict[str, Any], transaction: str | None) -> types.CallToolResult:
        record = self.runtime.begin_record(self.caller)
        t, base = record.id, record.base
        text = (
            f"Began transaction {t} from {DATA_VERSION} {base}. Now {STEPS}. What the calls "
            "change is kept only once you commit it. It is dropped an hour after its last change."
        )
        if self._queries:
            text += (
                f" To see what it changes in a query, call `{CLIQUET}.{CHANGES_SINCE}(...)` in it "
                f"with `since` {base}."
            )
        structured = {"transaction": t, DATA_VERSION: base}
        return types.CallToolResult(content=results.content(text), structured_content=structured)

    def _transaction_calls(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        listed = self.runtime.transaction_calls(self.caller, arguments[TRANSACTION])
        return results.as_json(listed, listed)

    def _commit(self, arguments: dict[str, Any], transaction: str | None) -> types.CallToolResult:
        t = arguments[TRANSACTION]
        outcome = self.runtime.commit_transaction(self.caller, t, self.agent)
        if not isinstance(outcome, Committed):
            return results.outcome(outcome, has_result=False)
        # The same answer the first time and again: every commit it kept, so each can be undone,
        # and the version of the data it left, which is the commit that kept them.
        text = tx.committed_text(t, outcome.commits, outcome.files, outcome.commit)
        structured: dict[str, Any] = {"commits": outcome.commits, "files": outcome.files}
        if outcome.commit is not None:
            structured[DATA_VERSION] = outcome.commit
        if outcome.effects is not None:
            structured["effects"] = outcome.effects
            text += programs.effects_text(outcome.effects)
        return types.CallToolResult(content=results.content(text), structured_content=structured)

    def _rollback(self, arguments: dict[str, Any], transaction: str | None) -> types.CallToolResult:
        t = arguments[TRANSACTION]
        self.runtime.rollback(self.caller, t)
        return types.CallToolResult(
            content=results.content(f"Rolled back transaction {t}. Nothing it did was kept.")
        )

    def _take_claim(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        record = self.runtime.take_claim(
            self.caller,
            arguments["keys"],
            arguments.get("minutes"),
            token_name=self.agent,
            transaction=transaction,
        )
        return results.claimed(record)

    def _renew_claim(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        record = self.runtime.renew_claim(
            self.caller, arguments[CLAIM_ID], arguments.get("minutes")
        )
        return results.claimed(record)

    def _release_claim(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        return results.claimed(self.runtime.release(self.caller, arguments[CLAIM_ID]))

    def _needs_you(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        limit = arguments.get("limit", tools.NEEDS_YOU_LIMIT)
        listed = self.runtime.needs_you(self.caller, limit=limit)
        return results.as_json(listed, listed)

    def _dismiss(self, arguments: dict[str, Any], transaction: str | None) -> types.CallToolResult:
        key = arguments["key"]
        found = self.runtime.dismiss(self.caller, key)
        text = f"Dismissed {key}." if found else f"Nothing needs you on {key}: nothing changed."
        return types.CallToolResult(
            content=results.content(text), structured_content={"dismissed": found}
        )

    def _effect_done(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        return self._report(fx.DONE, arguments)

    def _effect_failed(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        return self._report(fx.FAILED, arguments)

    def _report(self, status: str, arguments: dict[str, Any]) -> types.CallToolResult:
        effect = self.runtime.report(
            self.caller,
            status,
            arguments.get(CLAIM_ID),
            arguments.get("key"),
            result=arguments.get("result"),
            reason=arguments.get("reason"),
        )
        text = f"Reported {effect['key']} {status}."
        if effect["status"] != status:
            text = (
                f"{effect['key']} is {effect['status']}: another change completed it while you "
                "held its claim, so it stays done. Your claim ended."
            )
        return types.CallToolResult(content=results.content(text), structured_content=effect)

    def _effects(self, arguments: dict[str, Any], transaction: str | None) -> types.CallToolResult:
        limit = arguments.get("limit", tools.EFFECTS_LIMIT)
        listed = self.runtime.effects(self.caller, arguments.get("status"), limit)
        return results.as_json(listed, {"effects": listed})

    def _inbox_add(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        added = self.runtime.inbox_add_tool(self.caller, arguments, self.agent, self._handling)
        return results.as_json(added, added)

    def _inbox(self, arguments: dict[str, Any], transaction: str | None) -> types.CallToolResult:
        listed = self.runtime.inbox_list(
            self.caller,
            arguments.get("kind"),
            arguments.get("status", tools.INBOX_STATUSES[0]),
            arguments.get("subject"),
            arguments.get("limit", tools.INBOX_LIMIT),
        )
        return results.as_json(listed, {"items": listed})

    def _inbox_item(
        self, arguments: dict[str, Any], transaction: str | None
    ) -> types.CallToolResult:
        item = self.runtime.inbox_item(self.caller, arguments["key"])
        return results.as_json(item, item)
