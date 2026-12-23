"""The parts of an app's manifest that the web pages and the builder share."""

import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from cliquet import tools
from cliquet.claim_rules import (
    is_text_schema,
    is_wait_minutes,
    kind_name_problem,
    lengths,
    lengths_problem,
)
from cliquet.context import SHOWN, InboxItem
from cliquet.json_schema import defined, properties_of
from cliquet.manifest import title_problem
from cliquet.roles import access
from cliquet.vocabulary import LANGUAGES
from cliquet_server import icons

# An app's accent, as the SDK checks it, in lower case. The manifest comes from the sandbox,
# and the accent is written into a page's style, so the server checks it again.
ACCENT = re.compile(r"#[0-9a-f]{6}")


def accent(manifest: Mapping[str, Any]) -> str | None:
    """The app's accent from its manifest, as `#rrggbb`, or None when it has none."""
    value = manifest.get("accent")
    if not isinstance(value, str) or not ACCENT.fullmatch(value.lower()):
        return None
    return value.lower()


def language(manifest: Mapping[str, Any]) -> str | None:
    """The app's language from its manifest, or None when it isn't one Cliquet knows."""
    value = manifest.get("language")
    return value if isinstance(value, str) and value in LANGUAGES else None


def icon(manifest: Mapping[str, Any]) -> str | None:
    """The name of the app's icon from its manifest, or None when it has none the server
    can draw."""
    value = manifest.get("icon")
    return value if isinstance(value, str) and icons.known(value) else None


def checked_title(value: object) -> str | None:
    """A title from a manifest, the app's or a view's, as the SDK keeps it, or None when it
    isn't one the SDK accepts. The manifest comes from the sandbox, so the server checks the
    title again, and keeps the form it checked."""
    if not isinstance(value, str) or title_problem(value) is not None:
        return None
    return unicodedata.normalize("NFC", value).strip()


def label(name: str) -> str:
    """A tool's or an app's name, as a page shows it."""
    return name.replace("_", " ").replace("-", " ").capitalize()


def view_label(name: str, title: object) -> str:
    """A view's tab: the title its app gave it, or its name as a page shows it."""
    return checked_title(title) or label(name)


def title(manifest: Mapping[str, Any]) -> str | None:
    """The app's name as people read it, from its manifest, or None when it gave none."""
    return checked_title(manifest.get("title"))


def shown(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """What the lists of apps show of a version, as `Database.keep_shown` takes it."""
    return {
        "description": manifest["description"],
        "accent": accent(manifest),
        "icon": icon(manifest),
        "title": title(manifest),
    }


def letter(words: str | None, name: str) -> str:
    """The letter of an app's tile without an icon: its title's first letter or digit, so
    "(Beta) Stock" shows B, else its name's."""
    return next((c for c in words or "" if c.isalnum()), name[:1]).upper()


def tool_rows(manifest: dict[str, Any], role: str | None = None) -> list[dict[str, Any]]:
    """An app's tools, in the order the manifest lists them, for one role or for all."""
    rows = []
    for kind, key in (("action", "actions"), ("query", "queries"), ("view", "views")):
        for tool in manifest[key]:
            roles = tool["roles"]
            if role is not None and roles is not None and role not in roles:
                continue
            rows.append(
                {
                    "name": tool["name"],
                    "description": tool["description"],
                    "kind": kind,
                    "roles": roles,
                }
            )
    return rows


def first_view(manifest: dict[str, Any], role: str | None) -> str | None:
    """The view a role's page opens on, its first, or None for a role with none: as the
    role's server lists its views, without starting one."""
    views = access(manifest, role).views.values()
    return next((view["name"] for view in views if tools.view_problem(view) is None), None)


def rule_texts(manifest: dict[str, Any]) -> list[str]:
    """The descriptions of an app's invariants."""
    return [rule["description"] for rule in manifest["invariants"]]


def claim_problems(manifest: Mapping[str, Any]) -> list[str]:
    """Why the kinds of claim a manifest declares, what its actions claim or complete, its
    effects, or the kinds of item its inbox takes, can't be, one sentence each, or none. The
    SDK checked them, but the manifest comes from the sandbox, so the server checks them again
    before it keeps a version. A manifest without them, such as one from before claims, has
    none."""
    kinds = manifest.get("claimables", [])
    if not isinstance(kinds, list):
        return ["the manifest's claimables aren't a list"]
    roles = manifest.get("roles")
    roles = roles if isinstance(roles, list) else []
    problems, names, once, inbox = [], [], {}, {}
    for kind in kinds:
        problem = _kind_problem(kind, roles)
        if problem is None:
            names.append(kind["name"])
            if "once" in kind:
                once[kind["name"]] = kind
            if "inbox" in kind:
                inbox[kind["name"]] = kind
        else:
            problems.append(problem)
    if len(set(names)) != len(names):
        problems.append("the manifest declares a kind of claim twice")
    actions = manifest.get("actions")
    actions = actions if isinstance(actions, list) else []
    for action in actions:
        for problem in (
            _claims_problem(action, set(names), set(once)),
            _completes_problem(action, set(names)),
            _effect_problem(action, once),
        ):
            if problem is not None:
                problems.append(problem)
    effects = [action.get("name") for action in actions if _is_effect(action)]
    for name in once:
        if name not in effects:
            problems.append(
                f"the manifest's kind of claim {name!r} is claimed once, but no effect is named so"
            )
    return problems + _inbox_problems(manifest, inbox, roles, actions)


def reads_problems(manifest: Mapping[str, Any]) -> list[str]:
    """Why what a manifest's queries and views say they read can't be, one sentence each, or
    none: each `reads` a list of what Cliquet shows a query or a view, sorted and each once,
    as the SDK writes it, and `reads_listed` true when present. The manifest comes from the
    sandbox, so the server checks it again. A manifest from before `reads` has none."""
    problems = []
    if manifest.get("reads_listed", True) is not True:
        problems.append("the manifest's reads_listed isn't true")
    for kind, noun in (("queries", "query"), ("views", "view")):
        functions = manifest.get(kind)
        for function in functions if isinstance(functions, list) else []:
            if not isinstance(function, dict) or "reads" not in function:
                continue
            reads = function["reads"]
            if not (
                isinstance(reads, list)
                and reads
                and all(name in SHOWN for name in reads)
                and reads == sorted(set(reads))
            ):
                problems.append(
                    f"the manifest's {noun} {function.get('name')!r} reads something that isn't "
                    f"a sorted list of {', '.join(SHOWN)}, each once"
                )
    return problems


def _kind_problem(kind: Any, roles: list[Any]) -> str | None:
    """Why a kind of claim from a manifest can't be, or None. Its roles are null only in an app
    without roles, and its lengths are filled in."""
    if not isinstance(kind, dict):
        return "the manifest's kinds of claim must be objects"
    name = kind.get("name")
    if kind_name_problem(name) is not None:
        return "the manifest names a kind of claim with a name that isn't a plain word"
    description = kind.get("description")
    if not isinstance(description, str) or not description.strip():
        return f"the manifest's kind of claim {name!r} has no description"
    kept = kind.get("roles")
    if not (
        (kept is None and not roles)
        or (isinstance(kept, list) and all(isinstance(r, str) and r in roles for r in kept))
    ):
        return f"the manifest's kind of claim {name!r} names roles the app doesn't declare"
    minutes, longest = kind.get("minutes"), kind.get("max_minutes")
    problem = lengths_problem(minutes, longest)
    if minutes is None or longest is None or problem is not None:
        return f"the manifest's kind of claim {name!r}: {problem or 'its lengths are missing'}"
    if "once" in kind and kind["once"] is not True:
        return f"the manifest's kind of claim {name!r} has a `once` that isn't true"
    if "inbox" in kind and (kind["inbox"] is not True or "once" in kind):
        return f"the manifest's kind of claim {name!r} has an `inbox` that isn't true alone"
    return None


def _inbox_problems(
    manifest: Mapping[str, Any],
    claimables: Mapping[str, Any],
    roles: list[Any],
    actions: list[Any],
) -> list[str]:
    """Why the kinds of item a manifest's inbox declares can't be, one sentence each, or none:
    each one has the claimable of its name marked `inbox`, `claimables`, with the same roles
    and a claim's default lengths, and each such claimable has its kind. A manifest without an
    inbox has no such claimable."""
    kinds = manifest.get("inbox", [])
    if not isinstance(kinds, list) or ("inbox" in manifest and not kinds):
        return ["the manifest's inbox isn't a list of kinds of item"]
    problems, names = [], []
    for kind in kinds:
        problem = _inbox_kind_problem(kind, claimables, roles, actions)
        if problem is None:
            names.append(kind["name"])
        else:
            problems.append(problem)
    if len(set(names)) != len(names):
        problems.append("the manifest declares a kind of item twice")
    for name in claimables:
        if name not in names:
            problems.append(
                f"the manifest's kind of claim {name!r} is an inbox's, but no kind of item is "
                "named so"
            )
    return problems


def _inbox_kind_problem(
    kind: Any, claimables: Mapping[str, Any], roles: list[Any], actions: list[Any]
) -> str | None:
    """Why a kind of item from a manifest can't be, or None: a plain word, described, which
    names at least one of the app's roles in `add` and in `roles`, has its claimable, waits
    whole minutes up to 30 days, and has a handler fit for it, or none."""
    if not isinstance(kind, dict):
        return "the manifest's kinds of item must be objects"
    name = kind.get("name")
    if kind_name_problem(name) is not None:
        return "the manifest names a kind of item with a name that isn't a plain word"
    description = kind.get("description")
    if not isinstance(description, str) or not description.strip():
        return f"the manifest's kind of item {name!r} has no description"
    for word in ("add", "roles"):
        named = kind.get(word)
        if not (
            isinstance(named, list)
            and named
            and all(isinstance(role, str) and role in roles for role in named)
            and len(set(named)) == len(named)
        ):
            return f"the manifest's kind of item {name!r} has {word} that aren't the app's roles"
    claimable = claimables.get(name)
    if claimable is None:
        return f"the manifest's kind of item {name!r} has no kind of claim of its own"
    if claimable["roles"] != kind["roles"] or claimable["description"] != description:
        return f"the manifest's kind of item {name!r} and its kind of claim differ"
    if (claimable["minutes"], claimable["max_minutes"]) != lengths(None, None):
        return f"the manifest's kind of item {name!r} has a kind of claim of other lengths"
    if not is_wait_minutes(kind.get("wait_minutes")):
        return f"the manifest's kind of item {name!r} waits other than 0 to 30 days in minutes"
    return _handler_problem(kind, actions)


def _handler_problem(kind: dict[str, Any], actions: list[Any]) -> str | None:
    """Why the handler of a kind of item from a manifest can't be, or None: none, or an action
    that isn't an effect, takes the item alone, as `InboxItem`, is for every role that adds
    items, since it runs as the caller that added one, and doesn't complete its own kind."""
    name, handler = kind["name"], kind.get("handler")
    if handler is None:
        return None
    action = next(
        (one for one in actions if isinstance(one, dict) and one.get("name") == handler), None
    )
    if action is None or _is_effect(action):
        return f"the manifest's kind of item {name!r} is handled by something not an action"
    schema, item = action.get("input_schema"), "#/$defs/InboxItem"
    alone = list(properties_of(schema).values()) == [{"$ref": item}]
    if not alone or defined(item, schema) != InboxItem.model_json_schema():
        return f"the manifest's kind of item {name!r} has a handler that doesn't take the item"
    may = action.get("roles")
    if not isinstance(may, list) or not all(role in may for role in kind["add"]):
        return f"the manifest's kind of item {name!r} has a handler not for every role that adds"
    if _completes_kind(action, name):
        return f"the manifest's kind of item {name!r} has a handler that completes it"
    return None


def _completes_kind(action: dict[str, Any], kind: object) -> bool:
    """Whether an action from a manifest completes the kind named `kind`, for any argument."""
    completes = action.get("completes")
    return isinstance(completes, dict) and any(
        isinstance(kinds, list) and kind in kinds for kinds in completes.values()
    )


def _claims_problem(action: Any, kinds: set[str], effects: set[str]) -> str | None:
    """Why what an action from a manifest claims can't be, or None: each argument it names is
    plain text, and each kind one the manifest declares, but none of an effect, in `effects`,
    whose keys are claimed only once the change asking for one is kept, or with take_claim."""
    claims = action.get("claims") if isinstance(action, dict) else None
    if claims is None:
        return None
    name = action.get("name")
    if not isinstance(claims, dict):
        return f"the manifest's action {name!r} claims something that isn't an object"
    for argument, kind in claims.items():
        if not _is_text_argument(action, argument):
            return f"the manifest's action {name!r} claims {argument!r}, which isn't plain text"
        if not isinstance(kind, str) or kind not in kinds:
            return f"the manifest's action {name!r} claims {argument!r} as an undeclared kind"
        if kind in effects:
            return f"the manifest's action {name!r} claims {argument!r} as an effect's kind"
    return None


def _completes_problem(action: Any, kinds: set[str]) -> str | None:
    """Why what an action from a manifest completes can't be, or None: each argument it names is
    plain text, with a list of kinds the manifest declares, sorted and each once, as the SDK
    writes it."""
    completes = action.get("completes") if isinstance(action, dict) else None
    if completes is None:
        return None
    name = action.get("name")
    if not isinstance(completes, dict) or not completes:
        return (
            f"the manifest's action {name!r} completes something that isn't an object, or nothing"
        )
    for argument, completed in completes.items():
        if not _is_text_argument(action, argument):
            return f"the manifest's action {name!r} completes {argument!r}, which isn't plain text"
        if not (
            isinstance(completed, list)
            and completed
            and all(isinstance(kind, str) for kind in completed)
            and completed == sorted(set(completed))
        ):
            return (
                f"the manifest's action {name!r} completes {argument!r} as something that isn't "
                "a sorted list of kinds, each once"
            )
        if not set(completed) <= kinds:
            return f"the manifest's action {name!r} completes {argument!r} as an undeclared kind"
    return None


def _is_text_argument(action: dict[str, Any], argument: object) -> bool:
    """Whether an action from a manifest has `argument`, of plain text."""
    schema = action.get("input_schema")
    defs = schema.get("$defs") if isinstance(schema, dict) else None
    return isinstance(argument, str) and is_text_schema(properties_of(schema).get(argument), defs)


def _is_effect(action: Any) -> bool:
    """Whether an action from a manifest says it is an effect."""
    return isinstance(action, dict) and "effect" in action


def _effect_problem(action: Any, once: Mapping[str, Any]) -> str | None:
    """Why an effect from a manifest can't be, or None: its key names a plain-text argument,
    and the claimable named after it, among those claimed `once`, is for its roles, and lasts
    at most the default longest for its length, as the SDK writes it."""
    if not _is_effect(action):
        return None
    name, effect = action.get("name"), action["effect"]
    if not isinstance(effect, dict):
        return f"the manifest's effect {name!r} isn't an object"
    key = effect.get("key")
    if not _is_text_argument(action, key):
        return f"the manifest's effect {name!r} is keyed by {key!r}, which isn't plain text"
    if _completes_kind(action, name):
        return f"the manifest's effect {name!r} completes itself"
    kind = once.get(name) if isinstance(name, str) else None
    if kind is None:
        return f"the manifest's effect {name!r} has no kind of claim of its own, claimed once"
    if kind.get("roles") != action.get("roles"):
        return f"the manifest's effect {name!r} and its kind of claim are for different roles"
    if kind["max_minutes"] != lengths(kind["minutes"], None)[1]:
        return f"the manifest's effect {name!r} has a kind of claim whose longest isn't the default"
    return None
