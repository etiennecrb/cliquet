"""What crosses the pipe between an engine and the worker that runs the app's code, as JSON.

Each value Cliquet builds for a query or a view has a pair of functions: `claims_json` says how a
request carries the claims, and `claims_of` reads them back.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from cliquet.context import Claim, EffectItem, NeedsYou, NeedsYouItem

# The ops that name a function of the app: what it is, and its list in the manifest. The
# server's engine names what it asked for by it too.
NAMED_OPS = {
    "call": ("action", "actions"),
    "query": ("query", "queries"),
    "view": ("view", "views"),
}


# How much of a traceback a failed call's answer carries: its end, where the app's code is.
MAX_TRACEBACK = 8_000


def json_length(data: Any) -> int:
    """How many bytes `data` takes as compact UTF-8 JSON: what `MAX_RESULT` bounds."""
    return len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())


def claims_json(claims: Mapping[str, Claim] | None) -> list[dict[str, Any]]:
    """The live claims as a request to the worker carries them, each time as ISO text."""
    return [
        {
            "key": one.key,
            "by": one.by,
            "token_name": one.token_name,
            "until": one.until.isoformat(),
            "mine": one.mine,
        }
        for one in (claims or {}).values()
    ]


def claims_of(sent: Sequence[Mapping[str, Any]] | None) -> dict[str, Claim]:
    """The live claims a query or a view sees, from what a request to the worker carries: none
    for None, as for an app that declares no kind of claim."""
    return {
        one["key"]: Claim(
            one["key"],
            one["by"],
            one.get("token_name"),
            datetime.fromisoformat(one["until"]),
            bool(one["mine"]),
        )
        for one in sent or []
    }


def needs_you_json(needs_you: NeedsYou | None) -> dict[str, Any] | None:
    """What needs the caller as a request to the worker carries it, each time as ISO text:
    None when there is nothing to say, so the request carries nothing."""
    if needs_you is None or not (needs_you or needs_you.more or needs_you.not_kept):
        return None
    return {
        "items": [
            {
                "source": one.source,
                "key": one.key,
                "roles": list(one.roles),
                "since": one.since.isoformat(),
                "what": one.what,
            }
            for one in needs_you
        ],
        "more": needs_you.more,
        "not_kept": needs_you.not_kept,
    }


def needs_you_of(sent: Mapping[str, Any] | None) -> NeedsYou:
    """What needs the caller, from what `cliquet.needs_you` answers, as a request to the worker
    carries it too: nothing for None, as for an app whose actions complete nothing."""
    sent = sent or {}
    return NeedsYou(
        (
            NeedsYouItem(
                one["source"],
                one["key"],
                tuple(one["roles"]),
                datetime.fromisoformat(one["since"]),
                one["what"],
            )
            for one in sent.get("items") or []
        ),
        int(sent.get("more", 0)),
        int(sent.get("not_kept", 0)),
    )


def effects_json(effects: Sequence[EffectItem] | None) -> list[dict[str, Any]] | None:
    """The effects the caller may see as a request to the worker carries them, each time as
    ISO text: None when there are none, so the request carries nothing."""
    if not effects:
        return None
    return [
        {
            "effect": one.effect,
            "key": one.key,
            "arguments": dict(one.arguments),
            "status": one.status,
            "asked": one.asked.isoformat(),
            "since": one.since.isoformat(),
            "until": None if one.until is None else one.until.isoformat(),
            "result": one.result,
            "reason": one.reason,
        }
        for one in effects
    ]


def effects_of(sent: Sequence[Mapping[str, Any]] | None) -> tuple[EffectItem, ...]:
    """The effects the caller may see, from what `Runtime.effects_for_view` gives, as a request
    to the worker carries them too: none for None, as for an app with no effect."""
    return tuple(
        EffectItem(
            one["effect"],
            one["key"],
            dict(one["arguments"]),
            one["status"],
            datetime.fromisoformat(one["asked"]),
            datetime.fromisoformat(one["since"]),
            None if one.get("until") is None else datetime.fromisoformat(one["until"]),
            one.get("result"),
            one.get("reason"),
        )
        for one in sent or []
    )


def error_json(kind: str, message: str) -> dict[str, Any]:
    """The answer of a call that failed: `kind` says how, `message` what to tell the caller."""
    return {"error": {"kind": kind, "message": message}}
