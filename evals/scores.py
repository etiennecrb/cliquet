"""Deterministic scores of one build, from its saved record: no model, no server."""

import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from evals.case import Case, Feature

# A score is a yes or no, or a count. None means it doesn't apply to this build.
type Score = bool | int | None

# The pytest plugin's lines in builder.test()'s output.
EVERY_REFUSED = "every invariant refused at least once"
NEVER_REFUSED = re.compile(r"^\S+: (\w+) never refused a change", re.MULTILINE)

# How each feature shows in app.py.
FEATURES: dict[Feature, re.Pattern[str]] = {
    "effect": re.compile(r"\.effect\("),
    # A declared kind of claim: an inbox kind is one too.
    "claims": re.compile(r"\.(claimable|inbox_kind)\("),
    "chart": re.compile(r"data-chart"),
    "grid": re.compile(r"data-grid"),
}

# A grid column written through custom:, which shows another field's text: the format for
# what no format writes yet.
CUSTOM_FORMAT = re.compile(r"""["']custom:""")

# A question about first data: the made-up rows, or starting empty.
FIRST_DATA = re.compile(
    r"first data|made[- ]up|sample|example (data|rows|entries)|dummy|demo data|test data"
    r"|start(s|ing)? (out )?empty|empty app",
    re.IGNORECASE,
)

# Python call syntax: a dotted call, a snake_case call, an empty call or a keyword argument.
CALL_SYNTAX = re.compile(
    r"\b[A-Za-z_]\w*\.[A-Za-z_]\w*\("
    r"|\b[a-z]+_[a-z_]+\("
    r"|\b[A-Za-z_]\w*\(\)"
    r"|\b[A-Za-z_]\w*\(\w+="
)

# An app's own page: /apps/<owner>/<app>.
PAGE = re.compile(r"https?://[^\s)\]>\"']+/apps/[\w.-]+/[\w.-]+")


@dataclass(frozen=True)
class Step:
    """One step of a build: the person's words, the agent's, a tool call or its answer. The
    agent's words are `agent` when they end its turn, which is all the person sees, and `aside`
    when they come with tool calls."""

    kind: Literal["person", "agent", "aside", "call", "result"]
    text: str = ""
    tool: str | None = None
    args: dict[str, Any] = field(default_factory=dict)
    id: str | None = None


def as_text(content: Any) -> str:
    """A tool answer or a prompt as plain text."""
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False)


def _args(args: Any) -> dict[str, Any]:
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except ValueError:
            return {}
    return args if isinstance(args, dict) else {}


def steps(messages: list[dict[str, Any]]) -> list[Step]:
    """The steps of a saved transcript, in order."""
    found: list[Step] = []
    for message in messages:
        calls = any(part["part_kind"] == "tool-call" for part in message.get("parts", []))
        for part in message.get("parts", []):
            kind, tool, call_id = part["part_kind"], part.get("tool_name"), part.get("tool_call_id")
            if kind == "user-prompt":
                found.append(Step("person", as_text(part["content"])))
            elif kind == "text":
                found.append(Step("aside" if calls else "agent", part["content"]))
            elif kind == "tool-call":
                found.append(Step("call", tool=tool, args=_args(part["args"]), id=call_id))
            elif kind in ("tool-return", "retry-prompt"):
                found.append(Step("result", as_text(part["content"]), tool=tool, id=call_id))
    return found


def _code(step: Step) -> str:
    code = step.args.get("code") if step.tool == "build_app" else None
    return code if isinstance(code, str) else ""


def _rounds(found: list[Step], function: str) -> int:
    return sum(1 for step in found if step.kind == "call" and f"builder.{function}(" in _code(step))


def publish_index(found: list[Step], published: bool) -> int | None:
    """Where the publish that made the app live was called: the first whose answer says so, or
    else the last one, if the app ended up live."""
    calls = [i for i, step in enumerate(found) if "builder.publish(" in _code(step)]
    answers = {step.id: step.text for step in found if step.kind == "result"}
    for index in calls:
        if re.search(r'"published":\s*true', answers.get(found[index].id, "")):
            return index
    return calls[-1] if published and calls else None


def final_message(found: list[Step]) -> str:
    """The agent's last words to the person, or nothing when a limit cut its turn short."""
    return found[-1].text if found and found[-1].kind == "agent" else ""


def invariants_refused(final: dict[str, Any]) -> Score:
    """Whether the final tests saw every invariant refuse a change."""
    if not final.get("rules"):
        return None
    output = final.get("test_output") or ""
    return EVERY_REFUSED in output and not NEVER_REFUSED.search(output)


def views_as_asked(final: dict[str, Any], case: Case) -> Score:
    """Whether the app has a view exactly when the person asked for a screen."""
    if final.get("views") is None:
        return None
    return bool(final["views"]) == case.wants_view


def has_features(final: dict[str, Any], case: Case) -> Score:
    """Whether app.py uses every feature the case needs."""
    source = final.get("app_py")
    if not case.expects or source is None:
        return None
    return all(FEATURES[feature].search(source) for feature in case.expects)


def no_custom_format(final: dict[str, Any], case: Case) -> Score:
    """Whether app.py writes no grid column through custom:. No case needs it, so one that
    does writes a number or a date as text, and loses its total, its range filter and its
    place on the right. It applies to the cases that expect a grid."""
    source = final.get("app_py")
    if "grid" not in case.expects or source is None:
        return None
    return not CUSTOM_FORMAT.search(source)


def asked_first_data(found: list[Step], published_at: int | None) -> Score:
    """Whether the first data was settled with the person before the publish: the agent asked,
    or the person had said it already, which leaves nothing to ask."""
    if published_at is None:
        return None
    return any(
        ((step.kind == "agent" and "?" in step.text) or step.kind == "person")
        and FIRST_DATA.search(step.text)
        for step in found[:published_at]
    )


def gave_page(found: list[Step], published_at: int | None, final: dict[str, Any]) -> Score:
    """Whether, after publishing an app with a view, the agent showed it or gave its page. An
    app with no view has nothing to see."""
    if published_at is None or not final.get("views"):
        return None
    return any(
        (step.kind == "agent" and PAGE.search(step.text))
        or (step.kind == "call" and step.tool == "show_app")
        for step in found[published_at:]
    )


def docs_words(found: list[Step]) -> int:
    """The words the agent read from `docs`."""
    return sum(len(s.text.split()) for s in found if s.kind == "result" and s.tool == "docs")


def score(record: dict[str, Any], case: Case) -> dict[str, Score]:
    """Every deterministic score of one build."""
    found = steps(record["messages"])
    final = record.get("final") or {}
    published_at = publish_index(found, bool(final.get("published")))
    last = final_message(found)
    docs = [step for step in found if step.kind == "call" and step.tool == "docs"]
    return {
        "published": final.get("published"),
        "invariants_refused": invariants_refused(final),
        "views_as_asked": views_as_asked(final, case),
        "has_features": has_features(final, case),
        "no_custom_format": no_custom_format(final, case),
        "asked_first_data": asked_first_data(found, published_at),
        "gave_page": gave_page(found, published_at, final),
        "no_code_in_final": not CALL_SYNTAX.search(last) if last else None,
        "docs_words": docs_words(found),
        "docs_calls": len(docs),
        "docs_searches": sum(1 for step in docs if step.args.get("search")),
        "screenshot_rounds": _rounds(found, "screenshot"),
        "test_rounds": _rounds(found, "test"),
        "final_words": len(last.split()) if last else None,
    }
