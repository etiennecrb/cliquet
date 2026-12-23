"""The kinds an app declares: of claims, of effects and of inbox items."""

import inspect
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from cliquet.app import App, InboxKind
from cliquet.claim_rules import (
    DEFAULT_MAX_MINUTES,
    DEFAULT_MINUTES,
    is_wait_minutes,
    kind_name_problem,
    lengths,
    lengths_problem,
)
from cliquet.context import InboxItem

from .parts import Place, name_of, repeated, roles_of


def claimable_kinds(app: App, file: Place) -> list[dict[str, Any]]:
    """The kinds of keys the app's agents may claim, as `App.claimable` declared them, each
    with the roles that may claim it and its lengths, defaults filled in."""
    kinds = []
    for kind in app.claimables:
        place = file.declared("claimable", kind.name)
        problem = kind_name_problem(kind.name)
        if problem is not None:
            place.tell(problem)
        if not isinstance(kind.description, str) or not kind.description.strip():
            place.tell(
                "describe what its values are in one line, for agents, such as "
                '"A customer request, by its id as `requests` lists it"'
            )
        problem = lengths_problem(kind.minutes, kind.max_minutes)
        if problem is not None:
            place.tell(problem)
            minutes, longest = kind.minutes, kind.max_minutes
        else:
            minutes, longest = lengths(kind.minutes, kind.max_minutes)
        kinds.append(
            {
                "name": kind.name,
                "description": kind.description,
                "roles": roles_of(app, kind.roles, place),
                "minutes": minutes,
                "max_minutes": longest,
            }
        )
    names = [kind.name for kind in app.claimables if isinstance(kind.name, str)]
    for name in repeated(names):
        file.tell(f"two kinds of claim are named {name!r}. Rename one.")
    return kinds


def effect_kinds(app: App, actions: list[dict[str, Any]], file: Place) -> list[dict[str, Any]]:
    """The claimable of each effect, named after it, for its roles, which the agent that asked
    for it holds while it performs it, and which is claimed once. Its name is a plain word, as
    a kind's, and none the app declares, and its length is within a claim's."""
    declared = {kind.name for kind in app.claimables}
    kinds = []
    for spec, action in zip(app.actions, actions, strict=True):
        if spec.effect is None:
            continue
        name, place = action["name"], file.function(spec.fn)
        problem = kind_name_problem(name)
        if problem is not None:
            place.tell(
                f"an effect's name makes its keys, such as {name}:d-7, so it is a plain word: "
                "lower-case letters, digits and _, starting with a letter. Rename the function."
            )
        if any(name in completed for completed in action.get("completes", {}).values()):
            place.tell(
                f"it completes itself, {name}: an effect is done once its agent reports it. "
                "Complete it from another action, such as one that withdraws the event."
            )
        if name in declared:
            place.tell(
                f"a kind of claim is named {name!r} too. Rename one: an effect's keys are its own."
            )
        minutes = spec.effect.minutes
        # A kind's None is its default, but an effect's default is `App.effect`'s own.
        problem = (
            "minutes=None isn't a whole number of minutes. Give one, or leave it out."
            if minutes is None
            else lengths_problem(minutes, None)
        )
        if problem is not None:
            place.tell(problem)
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
    app: App, actions: list[dict[str, Any]], file: Place
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The kinds of item the app's inbox takes, as `App.inbox_kind` declared them, and the
    claimable of each, for its roles, with a claim's default lengths. A kind's name is a plain
    word, and no other kind's, nor an effect's."""
    taken = {kind.name for kind in app.claimables}
    effects = {name_of(spec.fn) for spec in app.actions if spec.effect is not None}
    kinds, claimables = [], []
    for kind in app.inbox_kinds:
        place = file.declared("inbox kind", kind.name)
        problem = kind_name_problem(kind.name)
        if problem is not None:
            place.tell(problem)
        for other, names in (("a kind of claim", taken), ("an effect", effects)):
            if kind.name in names:
                place.tell(f"{other} is named {kind.name!r} too. Rename one: its keys are its own.")
        if not isinstance(kind.description, str) or not kind.description.strip():
            place.tell(
                "describe what an item is in one line, for agents, such as "
                '"A helpdesk ticket, as the helpdesk sent it"'
            )
        if not app.roles:
            place.tell(
                "the app declares no roles, and an inbox kind names who adds its items and who "
                'handles them. Declare them in App(roles=[...]), such as ["collector", "intake"].'
            )
        add = _inbox_roles(app, "add", kind.add, place)
        roles = _inbox_roles(app, "roles", kind.roles, place)
        handler = _handler(app, kind, add, actions, place)
        kinds.append(
            {
                "name": kind.name,
                "description": kind.description,
                "add": add,
                "roles": roles,
                "wait_minutes": _wait_minutes(kind.wait, place),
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
        file.tell(f"two kinds of item are named {name!r}. Rename one.")
    return kinds, claimables


def _inbox_roles(app: App, word: str, roles: tuple[str, ...] | None, place: Place) -> list[str]:
    """The roles an inbox kind's `add` or `roles`, the `word`, names, in the app's order: at
    least one, each declared, or none in an app without roles, which can have no inbox."""
    if not app.roles:
        return []  # the kind's own problem, said once
    roles = roles or ()
    if not roles:
        place.tell(f"{word}=[] names no role. Name at least one of {', '.join(app.roles)}.")
    for role in roles:
        if role not in app.roles:
            place.tell(
                f"role {role!r} in {word}= is not declared in App (roles: {', '.join(app.roles)})"
            )
    return [role for role in app.roles if role in roles]


def _wait_minutes(wait: object, place: Place) -> int | None:
    """How long an inbox kind's item waits before it needs someone, in whole minutes from 0 to
    30 days, or None with a problem."""
    minute = timedelta(minutes=1)
    if isinstance(wait, timedelta) and not wait % minute and is_wait_minutes(wait // minute):
        return wait // minute
    place.tell(
        f"wait={wait!r} isn't a whole number of minutes from 0 to 30 days. Give a timedelta "
        "within those, such as timedelta(hours=4), or leave wait out for a day."
    )
    return None


def _handler(
    app: App, kind: InboxKind, add: list[str], actions: list[dict[str, Any]], place: Place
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
        place.tell(
            f"handler={name} isn't one of this app's actions. Pass a function decorated with "
            f"@{app.name}.action, or leave handler out."
        )
        return None
    if spec.effect is not None:
        place.tell(
            f"handler={name} is an effect, which an agent performs outside. Pass an action that "
            "applies the item to the data, or leave handler out."
        )
    action = next(one for one, of in zip(actions, app.actions, strict=True) if of is spec)
    problem = _handler_argument_problem(spec.fn)
    if problem is not None:
        place.tell(f"handler={name} {problem}")
    missing = [role for role in add if role not in (action["roles"] or ())]
    if missing:
        place.tell(
            f"handler={name} isn't for {', '.join(missing)}, which may add items, and a handler "
            "runs as the caller that added the item. Give it those roles, or take them out of add."
        )
    if any(kind.name in kinds for kinds in action.get("completes", {}).values()):
        place.tell(
            f"handler={name} completes {kind.name}, its own kind: its kept call completes the "
            "item already. Take the kind out of its completes."
        )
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
