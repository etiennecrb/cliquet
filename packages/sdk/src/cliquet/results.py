"""What a call of a tool answers over MCP: the text an agent reads, the same as data, and the
screen a view shows."""

import json
from typing import Any

import mcp_types as types

from cliquet import json_schema, programs, views
from cliquet.claims import Record as ClaimRecord
from cliquet.commits import Entry
from cliquet.runtime import Committed, Outcome, Refusal, claim_answer, history_entry
from cliquet.screens import FORMAT
from cliquet.tools import DATA_VERSION, REQUEST_ID, UNCHANGED


def inside(result: types.CallToolResult, transaction: str) -> types.CallToolResult:
    """An answer inside a transaction: its text starts with the transaction's id."""
    (content, *rest) = result.content
    if not isinstance(content, types.TextContent):
        return result
    text = f"In transaction {transaction}: {content.text}"
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text), *rest],
        structured_content=result.structured_content,
        is_error=result.is_error,
    )


def answer(text: str, structured: dict[str, Any] | None = None) -> types.CallToolResult:
    """An answer in words, with its `structured` form beside it, if it has one."""
    return types.CallToolResult(content=_content(text), structured_content=structured)


def error(text: str) -> types.CallToolResult:
    """The answer to a call that was refused or failed: `text` says why."""
    return types.CallToolResult(content=_content(text), is_error=True)


def as_json(data: Any, structured: dict[str, Any]) -> types.CallToolResult:
    """`data` as the JSON an agent reads, with its `structured` form beside it."""
    # Compact, as the size caps measure it: a person never reads it, and an agent that
    # wants it laid out can do it.
    return answer(compact(data), structured)


def _content(*texts: str) -> list[types.ContentBlock]:
    """Texts as an answer's content, each a block of its own."""
    return [types.TextContent(type="text", text=text) for text in texts]


def query_answer(data: Any, structured: dict[str, Any], version: str) -> types.CallToolResult:
    """A query's answer: the app's result, then Cliquet's own words, apart from it, with the
    version of the data it read. The structured content holds the version beside the result.
    """
    told = (
        f"{DATA_VERSION}: {version}. For a change that depends on this answer, pass it as "
        f"`{UNCHANGED}`: the change is refused if the data changed meanwhile."
    )
    result = as_json(data, {**structured, DATA_VERSION: version})
    result.content.extend(_content(told))
    return result


def program_answer(said: programs.Answered) -> types.CallToolResult:
    """A program's answer: its data, then Cliquet's words on it, then what it printed, which is
    text only, so the structured answer keeps its shape."""
    texts = said.texts()
    if said.data is None:
        return types.CallToolResult(content=_content(*texts), is_error=True)
    return types.CallToolResult(
        content=_content(compact(said.data), *texts), structured_content=said.data
    )


def view_answer(view: dict[str, Any], screen: dict[str, Any]) -> types.CallToolResult:
    """A view's result: the screen for the client to draw, and a line for the agent."""
    given = screen.get("arguments") or {}
    laid_out = f", laid out with {compact(given)}" if given else ""
    text = (
        f"The person now sees the screen {view['name']!r}{laid_out}: {view['description']}\n\n"
        "Don't repeat what it shows. To answer a question about the data, call the app's queries "
        "in a program."
    )
    return answer(text, screen)


def wraps(output_schema: Any) -> bool:
    """Whether a query's answer is `{"result": ...}`, beside the `data_version` Cliquet adds:
    when it isn't an object, or is one whose fields may hold a `data_version` of its own, as
    one that declares it, or a dict of any keys, may. Else the version goes beside its fields."""
    if json_schema.result_is_wrapped(output_schema):
        return True
    if not isinstance(output_schema, dict):
        return False
    properties = output_schema.get("properties")
    if not isinstance(properties, dict) or DATA_VERSION in properties:
        return True
    return output_schema.get("additionalProperties", False) is not False


def no_screen(view: dict[str, Any]) -> types.CallToolResult:
    """A view's result for a client that didn't say it draws MCP Apps: no screen to send."""
    text = (
        f"The screen {view['name']!r} can't be shown here: this client doesn't draw MCP Apps. "
        f"It shows: {view['description']}\n\n"
        "Answer from the app's queries instead, in a program. To see the screen, the person can "
        "open the app in a client that draws MCP Apps, such as Claude Desktop."
    )
    return answer(text)


def write_answer(outcome: Outcome, has_result: bool) -> types.CallToolResult:
    """A write's answer. `has_result` says the action declares a result (`-> None` doesn't)."""
    if isinstance(outcome, Refusal):
        # Only the reasons: a person may read this under a button. The server's instructions
        # already tell agents that a refused call changes nothing, and to fix the cause.
        return error(f"Refused: {outcome.message}" if outcome.message else str(outcome))
    assert isinstance(outcome, Committed)
    files = ", ".join(outcome.files) or "nothing"
    if outcome.replayed:
        text = f"This {REQUEST_ID} was already committed as {(outcome.commit or '')[:12]}, "
        text += f"changing {files}."
        if has_result:
            text += " Its result was given the first time only."
    elif outcome.commit is None and outcome.answered:
        # An effect asked for already: its body didn't run.
        text = "Nothing was changed."
    elif outcome.commit is None:
        text = "Done. Nothing needed to change."
    else:
        text = f"Done. Committed {outcome.commit[:12]}, changing {files}."
    if outcome.effects:
        text += programs.effects_text(outcome.effects, outcome.answered)
    result = outcome.result if has_result else None
    if result is not None:
        text += f" The action answered: {json.dumps(result, ensure_ascii=False)}"
    # Always the same shape, its commit, files and result, so a screen's result after an action
    # is always this object.
    structured = {"commit": outcome.commit, "files": outcome.files, "result": result}
    return answer(text, structured)


def claimed(record: ClaimRecord | Refusal) -> types.CallToolResult:
    """A claim's answer: its id, its keys and until when, or the refusal."""
    if isinstance(record, Refusal):
        return write_answer(record, has_result=False)
    taken = claim_answer(record)
    return as_json(taken, taken)


def changes(entries: list[Entry]) -> types.CallToolResult:
    """The history's answer: each change as an agent reads it."""
    data = [history_entry(entry) for entry in entries]
    return as_json(data, {"changes": data})


def compact(data: Any) -> str:
    """JSON on one line, as a model reads it best."""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def relayed(
    result: types.CallToolResult,
    routes: dict[str, tuple[str, str]],
    fixed: dict[str, Any],
    meta: dict[str, Any] | None = None,
) -> types.CallToolResult:
    """A view's result, with its screen relayed: the screen's calls go through another
    server's tools, by `views.relay_calls`, and `meta` added to its `_meta`, which the model
    never reads. An error, or a client's line of text without a screen, is returned as it is.
    Call it on a view's result only: an action's or a query's is the app's own data, whatever
    its shape."""
    screen = screen_of(result)
    if screen is None:
        return result
    routed = result.model_copy(
        update={"structured_content": views.relay_calls(screen, routes, fixed)}
    )
    return with_meta(routed, meta or {})


def with_meta(result: types.CallToolResult, meta: dict[str, Any]) -> types.CallToolResult:
    """A view's result that carries a screen, with `meta` added to its `_meta`, which the
    model never reads."""
    if not meta:
        return result
    return result.model_copy(update={"meta": {**(result.meta or {}), **meta}})


def screen_of(result: types.CallToolResult) -> dict[str, Any] | None:
    """The screen a view's result carries, or None for an error or a line of text."""
    screen = result.structured_content
    if result.is_error or not isinstance(screen, dict) or screen.get("screen") != FORMAT:
        return None
    return screen
