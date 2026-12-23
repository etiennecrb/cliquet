"""What each of Cliquet's built-ins answers a program, as a JSON schema, and what the program is
told of it: `functions` makes its stubs and its text from them."""

from typing import Any, Final

from pydantic import TypeAdapter

from cliquet.commits import HIDDEN_FIELDS, Entry
from cliquet.tools import (
    BEGIN_TRANSACTION,
    CHANGES_SINCE,
    CLAIMS,
    COMMIT_SCHEMA,
    COMMIT_TRANSACTION,
    DATA_VERSION,
    DISMISS,
    EFFECT_DONE,
    EFFECT_FAILED,
    EFFECTS,
    FILES_SCHEMA,
    HISTORY,
    INBOX,
    INBOX_ADD,
    INBOX_ITEM,
    NEEDS_YOU,
    RELEASE_CLAIM,
    RENEW_CLAIM,
    REVERT,
    ROLLBACK_TRANSACTION,
    TAKE_CLAIM,
    TRANSACTION_CALLS,
)


def _entry(*, claims: bool, completes: bool) -> dict[str, Any]:
    """The JSON schema of an entry of the history, as `history` answers it: an `Entry`
    without `HIDDEN_FIELDS`. Only an app that declares kinds of claim has `claim`, the claims
    a change was made under, and only one whose actions complete some `completed`, the keys a
    change completed."""
    schema = TypeAdapter(Entry).json_schema(mode="serialization")
    hidden = {*HIDDEN_FIELDS}
    if not claims:
        hidden.add("claim")
    if not completes:
        hidden.add("completed")
    properties = {name: one for name, one in schema["properties"].items() if name not in hidden}
    required = [name for name in schema["required"] if name not in hidden]
    return {**schema, "properties": properties, "required": required, "title": "AppChange"}


def history_answer(*, claims: bool, completes: bool) -> dict[str, Any]:
    """The JSON schema of what `history` answers (`_entry`)."""
    return {"type": "array", "items": _entry(claims=claims, completes=completes)}


_STRING = {"type": "string"}
_OPTIONAL = {"anyOf": [{"type": "string"}, {"type": "null"}]}
_CHANGES: dict[str, Any] = {
    "title": "AppChanges",
    "type": "object",
    "properties": {
        "query": {"type": "string"},
        "since": {"type": "string"},
        "then": {**_OPTIONAL, "description": "The version compared from"},
        "now": {**_OPTIONAL, "description": "The version compared to: the next since"},
        "added": {"type": "array", "items": {}, "description": "The new items, or new value"},
        "removed": {"type": "array", "items": {}, "description": "The items gone, or old value"},
    },
    "required": ["query", "since", "then", "now", "added", "removed"],
}
# What `revert` answers in a program: the undo's commit, and the files it wrote.
_UNDONE: dict[str, Any] = {
    "title": "AppUndone",
    "type": "object",
    "properties": {
        "commit": {
            **COMMIT_SCHEMA,
            "description": (
                "The commit that kept the undo: null when nothing had to change, or when the "
                "program is kept as one change, whose own commit keeps the undo."
            ),
        },
        "files": FILES_SCHEMA,
    },
    "required": ["commit", "files"],
}
_BEGUN: dict[str, Any] = {
    "title": "AppTransaction",
    "type": "object",
    "properties": {
        "transaction": _STRING,
        DATA_VERSION: {**_STRING, "description": "The version it began from"},
    },
    "required": ["transaction", DATA_VERSION],
}
_CALLS: dict[str, Any] = {
    "title": "AppTransactionCalls",
    "type": "object",
    "properties": {
        "transaction": _STRING,
        "began": _STRING,
        "calls": {
            "type": "array",
            "items": {
                "title": "AppTransactionCall",
                "type": "object",
                "properties": {
                    "action": _STRING,
                    "commit": _STRING,
                    "arguments": {
                        "anyOf": [{"type": "object"}, {"type": "null"}],
                        "description": "None once they were too long to keep",
                    },
                    "files": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Each with its file, and lines added and removed",
                    },
                },
                "required": ["action", "commit", "arguments", "files"],
            },
        },
    },
    "required": ["transaction", "began", "calls"],
}
_CLAIM: dict[str, Any] = {
    "title": "AppClaim",
    "type": "object",
    "properties": {
        "claim": {**_STRING, "description": f"Its id, to give a later program in {CLAIMS}"},
        "keys": {"type": "array", "items": _STRING},
        "until": {**_STRING, "description": "When it ends, or ended once released"},
    },
    "required": ["claim", "keys", "until"],
}
_NEEDS_YOU: dict[str, Any] = {
    "title": "AppNeedsYou",
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "description": "Oldest first",
            "items": {
                "title": "AppNeedsYouItem",
                "type": "object",
                "properties": {
                    "source": {
                        **_STRING,
                        "description": "What it comes from: claim, effect, or inbox",
                    },
                    "key": {**_STRING, "description": "Such as investigation:r-12"},
                    "roles": {
                        "type": "array",
                        "items": _STRING,
                        "description": "The roles it is for",
                    },
                    "since": {**_STRING, "description": "Since when it needs you"},
                    "what": {**_STRING, "description": "What to do"},
                },
                "required": ["source", "key", "roles", "since", "what"],
            },
        },
        "more": {"type": "integer", "description": "The items past limit"},
        "not_kept": {
            "type": "integer",
            "description": "The items dropped past the most the app keeps, and not kept",
        },
    },
    "required": ["items", "more", "not_kept"],
}
_EFFECT: dict[str, Any] = {
    "title": "AppEffect",
    "type": "object",
    "properties": {
        "effect": _STRING,
        "key": {**_STRING, "description": "Such as tell_customer:d-7"},
        "arguments": {"type": "object", "description": "The arguments it was asked with"},
        "status": {
            **_STRING,
            "description": "waiting, claimed, done, failed or ambiguous",
        },
        "until": {**_OPTIONAL, "description": "When its claim ends, while it is claimed"},
        "asked": {**_STRING, "description": "When it was asked for"},
        "result": {"description": "A done one's result, as it was reported"},
        "reason": {**_OPTIONAL, "description": "Why a failed one failed, as it was reported"},
    },
    "required": ["effect", "key", "arguments", "status", "until", "asked", "result", "reason"],
}
_INBOX_ADDED: dict[str, Any] = {
    "title": "AppInboxAdded",
    "type": "object",
    "properties": {
        "key": {**_STRING, "description": "Such as ticket:i-41"},
        "status": {**_STRING, "description": "waiting, claimed or done"},
        "new": {"type": "boolean", "description": "False when it was added before"},
        "handler": {
            "anyOf": [
                {
                    "title": "AppInboxHandled",
                    "type": "object",
                    "properties": {
                        "kept": {"type": "boolean"},
                        "commit": {**_OPTIONAL, "description": "Null when it changed nothing"},
                        "refusal": {**_OPTIONAL, "description": "Why it was refused"},
                    },
                    "required": ["kept", "commit", "refusal"],
                },
                {"type": "null"},
            ],
            "description": "What its kind's handler did with a new item: null when none ran",
        },
    },
    "required": ["key", "status", "new", "handler"],
}
_INBOX_FIELDS: dict[str, Any] = {
    "key": {**_STRING, "description": "Such as ticket:i-41"},
    "kind": _STRING,
    "source": _STRING,
    "id": {**_STRING, "description": "Its id in its source"},
    "subject": _STRING,
    "added": {**_STRING, "description": "When it was added"},
    "status": {**_STRING, "description": "waiting, claimed or done"},
    "refusal": {**_OPTIONAL, "description": "Why its kind's handler refused it, if it did"},
}
_INBOX_LISTED: dict[str, Any] = {
    "title": "AppInboxListed",
    "type": "object",
    "properties": {
        **_INBOX_FIELDS,
        "files": {"type": "array", "items": _STRING, "description": "Its files' names"},
    },
    "required": [*_INBOX_FIELDS, "files"],
}
_INBOX_ITEM: dict[str, Any] = {
    "title": "AppInboxItem",
    "type": "object",
    "properties": {
        **_INBOX_FIELDS,
        "text": _STRING,
        "fields": {"type": "object"},
        "files": {
            "type": "array",
            "items": {
                "title": "AppInboxFile",
                "type": "object",
                "properties": {
                    "name": _STRING,
                    "size": {"type": "integer", "description": "In bytes"},
                },
                "required": ["name", "size"],
            },
            "description": "Its files: give one to an action as inbox:<key>/<name>",
        },
        "done_at": {**_OPTIONAL, "description": "When it was done"},
        "commit": {**_OPTIONAL, "description": "The commit that completed it, if any"},
    },
    "required": [*_INBOX_FIELDS, "text", "fields", "files", "done_at", "commit"],
}
_COMMITTED: dict[str, Any] = {
    "title": "AppCommitted",
    "type": "object",
    "properties": {
        "commits": {"type": "array", "items": _STRING, "description": "Oldest first"},
        "files": {"type": "array", "items": _STRING},
        DATA_VERSION: {**_STRING, "description": "The version it left, when it kept any"},
    },
    "required": ["commits", "files"],
}
# What `commit_transaction` answers in an app with effects: those its calls asked for too.
COMMITTED_EFFECTS: dict[str, Any] = {
    **_COMMITTED,
    "properties": {
        **_COMMITTED["properties"],
        "effects": {
            "type": "array",
            "items": {
                "title": "AppAskedEffect",
                "type": "object",
                "properties": {
                    "effect": _STRING,
                    "key": _STRING,
                    "arguments": {"type": "object"},
                    "status": _STRING,
                    "claim": {**_OPTIONAL, "description": "Yours, to report it by"},
                    "until": {**_OPTIONAL, "description": "When its claim ends"},
                },
                "required": ["effect", "key", "arguments", "status", "claim", "until"],
            },
            "description": "Those its calls asked for, each claimed for you",
        },
    },
}
# The built-ins a program calls as functions, in their order, each with the JSON schema
# of what it answers, and what a program is told of it, when the table's own words don't fit.
BUILT_IN_ANSWERS: Final[dict[str, tuple[dict[str, Any] | None, str | None]]] = {
    HISTORY: (history_answer(claims=True, completes=True), None),
    CHANGES_SINCE: (_CHANGES, None),
    REVERT: (_UNDONE, None),
    BEGIN_TRANSACTION: (
        _BEGUN,
        "Begin a transaction, whose changes are kept only once it is committed: run the program "
        "that makes them with transaction set to its id, for the person to review.",
    ),
    TRANSACTION_CALLS: (
        _CALLS,
        "The calls of your open transaction, oldest first, with the files each changed.",
    ),
    COMMIT_TRANSACTION: (
        _COMMITTED,
        "Commit a transaction: keep its calls' changes, one commit each. Raises Refused, "
        "keeping nothing, if someone else changed the data since it began.",
    ),
    ROLLBACK_TRANSACTION: (None, "Roll back a transaction: nothing its calls changed is kept."),
    TAKE_CLAIM: (_CLAIM, None),
    RENEW_CLAIM: (_CLAIM, None),
    RELEASE_CLAIM: (_CLAIM, None),
    NEEDS_YOU: (_NEEDS_YOU, None),
    DISMISS: ({"type": "boolean"}, None),
    EFFECT_DONE: (_EFFECT, None),
    EFFECT_FAILED: (_EFFECT, None),
    EFFECTS: ({"type": "array", "items": _EFFECT}, None),
    INBOX_ADD: (_INBOX_ADDED, None),
    INBOX: ({"type": "array", "items": _INBOX_LISTED}, None),
    INBOX_ITEM: (_INBOX_ITEM, None),
}
