"""The kinds an app declares, of claims, effects and inbox items, and what its actions claim
and complete."""

import inspect
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Any

from cliquet.app import App, Claimable, Effect, InboxKind
from cliquet.claim_rules import (
    DEFAULT_MAX_MINUTES,
    DEFAULT_MINUTES,
    is_text_schema,
    is_wait_minutes,
    kind_name_problem,
    lengths,
    lengths_problem,
)
from cliquet.context import InboxItem
from cliquet.errors import Problem
from cliquet.json_schema import properties_of

from .parts import name_of, repeated, roles_of, where_is


def claimable_kinds(app: App, file: str, problems: list[Problem]) -> list[dict[str, Any]]:
    """The kinds of keys the app's agents may claim, as `App.claimable` declared them, each
    with the roles that may claim it and its lengths, defaults filled in."""
    kinds = []
    for kind in app.claimables:
        where = f"{file} claimable {kind.name!r}"
        problem = kind_name_problem(kind.name)
        if problem is not None:
            problems.append(Problem(where, problem))
        if not isinstance(kind.description, str) or not kind.description.strip():
            message = (
                "describe what its values are in one line, for agents, such as "
                '"A customer request, by its id as `requests` lists it"'
            )
            problems.append(Problem(where, message))
        problem = lengths_problem(kind.minutes, kind.max_minutes)
        if problem is not None:
            problems.append(Problem(where, problem))
            minutes, longest = kind.minutes, kind.max_minutes
        else:
            minutes, longest = lengths(kind.minutes, kind.max_minutes)
        kinds.append(
            {
                "name": kind.name,
                "description": kind.description,
                "roles": roles_of(app, kind.roles, where, problems),
                "minutes": minutes,
                "max_minutes": longest,
            }
        )
    names = [kind.name for kind in app.claimables if isinstance(kind.name, str)]
    for name in repeated(names):
        problems.append(Problem(file, f"two kinds of claim are named {name!r}. Rename one."))
    return kinds


def effect_kinds(
    app: App, actions: list[dict[str, Any]], file: str, problems: list[Problem]
) -> list[dict[str, Any]]:
    """The claimable of each effect, named after it, for its roles, which the agent that asked
    for it holds while it performs it, and which is claimed once. Its name is a plain word, as
    a kind's, and none the app declares, and its length is within a claim's."""
    declared = {kind.name for kind in app.claimables}
    kinds = []
    for spec, action in zip(app.actions, actions, strict=True):
        if spec.effect is None:
            continue
        name, where = action["name"], where_is(spec.fn, file)
        problem = kind_name_problem(name)
        if problem is not None:
            message = (
                f"an effect's name makes its keys, such as {name}:d-7, so it is a plain word: "
                "lower-case letters, digits and _, starting with a letter. Rename the function."
            )
            problems.append(Problem(where, message))
        if any(name in kinds for kinds in action.get("completes", {}).values()):
            message = (
                f"it completes itself, {name}: an effect is done once its agent reports it. "
                "Complete it from another action, such as one that withdraws the event."
            )
            problems.append(Problem(where, message))
        if name in declared:
            message = (
                f"a kind of claim is named {name!r} too. Rename one: an effect's keys are its own."
            )
            problems.append(Problem(where, message))
        minutes = spec.effect.minutes
        # A kind's None is its default, but an effect's default is `App.effect`'s own.
        problem = (
            "minutes=None isn't a whole number of minutes. Give one, or leave it out."
            if minutes is None
            else lengths_problem(minutes, None)
        )
        if problem is not None:
            problems.append(Problem(where, problem))
            longest = None
        else:
            minutes, longest = lengths(minutes, None)
        kinds.append(
            {
                "name": name,
                "description": next(iter(action["description"].splitlines()), ""),
                "roles": action["roles"],
                "minutes": minutes,
                "max_minutes": longest,
                "once": True,
            }
        )
    return kinds


def inbox_kinds(
    app: App, actions: list[dict[str, Any]], file: str, problems: list[Problem]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The kinds of item the app's inbox takes, as `App.inbox_kind` declared them, and the
    claimable of each, for its roles, with a claim's default lengths. A kind's name is a plain
    word, and no other kind's, nor an effect's."""
    taken = {kind.name for kind in app.claimables}
    effects = {name_of(spec.fn) for spec in app.actions if spec.effect is not None}
    kinds, claimables = [], []
    for kind in app.inbox_kinds:
        where = f"{file} inbox kind {kind.name!r}"
        problem = kind_name_problem(kind.name)
        if problem is not None:
            problems.append(Problem(where, problem))
        for other, names in (("a kind of claim", taken), ("an effect", effects)):
            if kind.name in names:
                message = f"{other} is named {kind.name!r} too. Rename one: its keys are its own."
                problems.append(Problem(where, message))
        if not isinstance(kind.description, str) or not kind.description.strip():
            message = (
                "describe what an item is in one line, for agents, such as "
                '"A helpdesk ticket, as the helpdesk sent it"'
            )
            problems.append(Problem(where, message))
        if not app.roles:
            message = (
                "the app declares no roles, and an inbox kind names who adds its items and who "
                'handles them. Declare them in App(roles=[...]), such as ["collector", "intake"].'
            )
            problems.append(Problem(where, message))
        add = _inbox_roles(app, "add", kind.add, where, problems)
        roles = _inbox_roles(app, "roles", kind.roles, where, problems)
        handler = _handler(app, kind, add, actions, where, problems)
        kinds.append(
            {
                "name": kind.name,
                "description": kind.description,
                "add": add,
                "roles": roles,
                "wait_minutes": _wait_minutes(kind.wait, where, problems),
                "handler": handler,
            }
        )
        claimables.append(
            {
                "name": kind.name,
                "description": kind.description,
                "roles": roles,
                "minutes": DEFAULT_MINUTES,
                "max_minutes": DEFAULT_MAX_MINUTES,
                "inbox": True,
            }
        )
    names = [kind.name for kind in app.inbox_kinds if isinstance(kind.name, str)]
    for name in repeated(names):
        problems.append(Problem(file, f"two kinds of item are named {name!r}. Rename one."))
    return kinds, claimables


def _inbox_roles(
    app: App, word: str, roles: tuple[str, ...] | None, where: str, problems: list[Problem]
) -> list[str]:
    """The roles an inbox kind's `add` or `roles`, the `word`, names, in the app's order: at
    least one, each declared, or none in an app without roles, which can have no inbox."""
    if not app.roles:
        return []  # the kind's own problem, said once
    roles = roles or ()
    if not roles:
        message = f"{word}=[] names no role. Name at least one of {', '.join(app.roles)}."
        problems.append(Problem(where, message))
    for role in roles:
        if role not in app.roles:
            message = (
                f"role {role!r} in {word}= is not declared in App (roles: {', '.join(app.roles)})"
            )
            problems.append(Problem(where, message))
    return [role for role in app.roles if role in roles]


def _wait_minutes(wait: object, where: str, problems: list[Problem]) -> int | None:
    """How long an inbox kind's item waits before it needs someone, in whole minutes from 0 to
    30 days, or None with a problem."""
    minute = timedelta(minutes=1)
    if isinstance(wait, timedelta) and not wait % minute and is_wait_minutes(wait // minute):
        return wait // minute
    message = (
        f"wait={wait!r} isn't a whole number of minutes from 0 to 30 days. Give a timedelta "
        "within those, such as timedelta(hours=4), or leave wait out for a day."
    )
    problems.append(Problem(where, message))
    return None


def _handler(
    app: App,
    kind: InboxKind,
    add: list[str],
    actions: list[dict[str, Any]],
    where: str,
    problems: list[Problem],
) -> str | None:
    """The name of an inbox kind's handler, or None when it has none: one of the app's actions,
    not an effect, that takes the item alone, as `item: InboxItem`, may be called by every role
    in `add`, since it runs as the caller that added one, and doesn't complete its own
    kind, since its kept call completes the item already."""
    if kind.handler is None:
        return None
    name = name_of(kind.handler)
    spec = app.find_action(kind.handler)
    if spec is None:
        message = (
            f"handler={name} isn't one of this app's actions. Pass a function decorated with "
            f"@{app.name}.action, or leave handler out."
        )
        problems.append(Problem(where, message))
        return None
    if spec.effect is not None:
        message = (
            f"handler={name} is an effect, which an agent performs outside. Pass an action that "
            "applies the item to the data, or leave handler out."
        )
        problems.append(Problem(where, message))
    action = next(one for one, of in zip(actions, app.actions, strict=True) if of is spec)
    problem = _handler_argument_problem(spec.fn)
    if problem is not None:
        problems.append(Problem(where, f"handler={name} {problem}"))
    missing = [role for role in add if role not in (action["roles"] or ())]
    if missing:
        message = (
            f"handler={name} isn't for {', '.join(missing)}, which may add items, and a handler "
            "runs as the caller that added the item. Give it those roles, or take them out of add."
        )
        problems.append(Problem(where, message))
    if any(kind.name in kinds for kinds in action.get("completes", {}).values()):
        message = (
            f"handler={name} completes {kind.name}, its own kind: its kept call completes the "
            "item already. Take the kind out of its completes."
        )
        problems.append(Problem(where, message))
    return name


def _handler_argument_problem(fn: Callable[..., Any]) -> str | None:
    """Why an action can't take an inbox item, or None when it takes it alone, as
    `item: InboxItem`, with no default. A signature that can't be read is the action's own
    problem."""
    try:
        parameters = list(inspect.signature(fn, eval_str=True).parameters.values())[1:]
    except Exception:
        return None
    if len(parameters) != 1:
        return (
            f"takes {len(parameters)} arguments besides ctx, and a handler takes the item alone. "
            "Give it one, `item: InboxItem`, from cliquet."
        )
    (one,) = parameters
    if one.annotation is not InboxItem or one.default is not one.empty:
        return (
            f"takes `{one.name}` as something else than the item. Annotate it "
            f"`{one.name}: InboxItem`, from cliquet, with no default."
        )
    return None


def claimed_arguments(
    app: App,
    claims: object,
    schema: dict[str, Any] | None,
    names: dict[str, str],
    where: str,
    problems: list[Problem],
) -> dict[str, str]:
    """The arguments an action claims, by their names in its schema, each with its kind's
    name. `claims` names each by its Python name or its alias, and `names` maps the Python
    names to the schema's. Each must be plain text, and each kind one this app declares."""
    if not claims:
        return {}
    example = 'such as claims={"request": REQUEST}, where REQUEST = app.claimable(...)'
    if not isinstance(claims, Mapping):
        message = f"claims= maps its arguments to the kinds the app declares, {example}"
        problems.append(Problem(where, message))
        return {}
    claimed = {}
    for argument, kind in claims.items():
        key = _key_argument("claims", argument, schema, names, where, problems)
        if _effect(app, kind):
            message = (
                f"it claims `{argument}` as the effect {name_of(kind)}, whose keys are claimed "
                "only once the change asking for one is kept, or with take_claim. Claim a kind "
                f"this app declares, {example}."
            )
            problems.append(Problem(where, message))
        elif not _declared(app, kind):
            what = _undeclared(kind)
            message = f"it claims `{argument}` as {what}. Pass a kind this app declares, {example}."
            problems.append(Problem(where, message))
        elif key in claimed:
            message = f"it claims `{key}` twice, by its name and its alias. Claim it once."
            problems.append(Problem(where, message))
        elif key is not None:
            claimed[key] = kind.name
    return claimed


def completed_arguments(
    app: App,
    completes: object,
    schema: dict[str, Any] | None,
    names: dict[str, str],
    where: str,
    problems: list[Problem],
) -> dict[str, list[str]]:
    """The arguments whose keys an action completes, by their names in its schema, each with
    the names of its kinds, sorted, once each. `completes` names each argument as `claims`
    does, with one kind or a list of them, each one this app declares or one of its effects,
    named after it."""
    if not completes:
        return {}
    example = (
        'such as completes={"request": INVESTIGATION} or {"request": [DECISION, INVESTIGATION]}, '
        "where INVESTIGATION = app.claimable(...), or an effect's function"
    )
    if not isinstance(completes, Mapping):
        message = f"completes= maps its arguments to the kinds the app declares, {example}"
        problems.append(Problem(where, message))
        return {}
    completed: dict[str, list[str]] = {}
    for argument, given in completes.items():
        key = _key_argument("completes", argument, schema, names, where, problems)
        kinds = list(given) if isinstance(given, list | tuple) else [given]
        undeclared = [kind for kind in kinds if not _declared(app, kind) and not _effect(app, kind)]
        if not kinds:
            message = f"it completes `{argument}` as no kind. Name one at least, {example}."
            problems.append(Problem(where, message))
        elif undeclared:
            what = _undeclared(undeclared[0])
            message = (
                f"it completes `{argument}` as {what}. Pass a kind this app declares, or a "
                f"list of them, {example}."
            )
            problems.append(Problem(where, message))
        elif key in completed:
            message = f"it completes `{key}` twice, by its name and its alias. Name it once."
            problems.append(Problem(where, message))
        elif key is not None:
            named = [name_of(kind) if _effect(app, kind) else kind.name for kind in kinds]
            # A kind's name that isn't text is the kind's own problem, said once.
            if all(isinstance(name, str) for name in named):
                completed[key] = sorted(set(named))
    return completed


def effect_key(
    effect: Effect,
    schema: dict[str, Any] | None,
    names: dict[str, str],
    where: str,
    problems: list[Problem],
) -> str | None:
    """The name in its schema of the argument an effect's `key` names, by its Python name or
    its alias, or None for one it doesn't have. It must be plain text."""
    unknown = (
        f"key={effect.key!r} names no argument of it. Name the argument whose value names "
        "the event, such as `decision` for `decision: str`."
    )
    not_text = (
        f"its key, `{effect.key}`, isn't plain text: an effect's key is its name and the "
        "argument's value, such as tell_customer:d-7. Type it as `str`, a `Literal` or an "
        "enum of strings, without None, or key it by another argument."
    )
    return _text_argument(effect.key, schema, names, where, problems, unknown, not_text)


def _key_argument(
    word: str,
    argument: object,
    schema: dict[str, Any] | None,
    names: dict[str, str],
    where: str,
    problems: list[Problem],
) -> str | None:
    """The name in its schema of an argument that `claims` or `completes`, the `word`, names
    by its Python name or its alias, or None for one it doesn't have. It must be plain text."""
    unknown = (
        f"{word}={{{argument!r}: ...}} names no argument of it. Name the argument whose "
        "value is a key, such as `request` for `request: str`."
    )
    not_text = (
        f"it {word} `{argument}`, which isn't plain text: a key is its kind and the "
        "argument's value, such as request:r-12. Type it as `str`, a `Literal` or an "
        f"enum of strings, without None, or {word.removesuffix('s')} another argument."
    )
    return _text_argument(argument, schema, names, where, problems, unknown, not_text)


def _text_argument(
    argument: object,
    schema: dict[str, Any] | None,
    names: dict[str, str],
    where: str,
    problems: list[Problem],
    unknown: str,
    not_text: str,
) -> str | None:
    """The name in its schema of the argument named `argument`, by its Python name or its
    alias, or None for one it doesn't have, with the problem `unknown`. One that isn't plain
    text has the problem `not_text`."""
    if schema is None:
        return None  # its arguments' own problem, said once
    properties = properties_of(schema)
    key = None
    if isinstance(argument, str):
        key = ({name: name for name in properties} | names).get(argument)
    if key is None:
        problems.append(Problem(where, unknown))
    elif not is_text_schema(properties[key], schema.get("$defs")):
        problems.append(Problem(where, not_text))
    return key


def _declared(app: App, kind: object) -> bool:
    """Whether `kind` is one this app declared, a kind of claim or of item, by identity."""
    declared = [*app.claimables, *app.inbox_kinds]
    return isinstance(kind, Claimable) and any(kind is one for one in declared)


def _effect(app: App, fn: object) -> bool:
    """Whether `fn` is the function of one of this app's effects."""
    spec = app.find_action(fn)
    return spec is not None and spec.effect is not None


def _undeclared(kind: object) -> str:
    """What a kind an action names, that the app didn't declare, is."""
    if isinstance(kind, Claimable):
        return f"the kind {kind.name!r}, which this app didn't declare"
    if callable(kind):
        return f"the function {getattr(kind, '__name__', '')!r}, which isn't a kind"
    return f"{kind!r}, which isn't a kind"
