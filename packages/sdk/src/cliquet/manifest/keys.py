"""The arguments of an action whose values are keys: those it claims or completes, and an
effect's own."""

from collections.abc import Mapping

from cliquet.app import App, Claimable, Effect
from cliquet.claim_rules import is_text_schema
from cliquet.json_schema import properties_of

from .parts import Place, name_of
from .schemas import Arguments


def claimed_arguments(app: App, claims: object, takes: Arguments, place: Place) -> dict[str, str]:
    """The arguments an action claims, of those it `takes`, by their names in its schema, each
    with its kind's name. `claims` names each by its Python name or its alias. Each must be
    plain text, and each kind one this app declares."""
    if not claims:
        return {}
    example = 'such as claims={"request": REQUEST}, where REQUEST = app.claimable(...)'
    if not isinstance(claims, Mapping):
        place.tell(f"claims= maps its arguments to the kinds the app declares, {example}")
        return {}
    claimed = {}
    for argument, kind in claims.items():
        key = _key_argument("claims", argument, takes, place)
        if _effect(app, kind):
            place.tell(
                f"it claims `{argument}` as the effect {name_of(kind)}, whose keys are claimed "
                "only once the change asking for one is kept, or with take_claim. Claim a kind "
                f"this app declares, {example}."
            )
        elif not _declared(app, kind):
            what = _undeclared(kind)
            place.tell(
                f"it claims `{argument}` as {what}. Pass a kind this app declares, {example}."
            )
        elif key in claimed:
            place.tell(f"it claims `{key}` twice, by its name and its alias. Claim it once.")
        elif key is not None:
            claimed[key] = kind.name
    return claimed


def completed_arguments(
    app: App, completes: object, takes: Arguments, place: Place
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
        place.tell(f"completes= maps its arguments to the kinds the app declares, {example}")
        return {}
    completed: dict[str, list[str]] = {}
    for argument, given in completes.items():
        key = _key_argument("completes", argument, takes, place)
        kinds = list(given) if isinstance(given, list | tuple) else [given]
        undeclared = [kind for kind in kinds if not _declared(app, kind) and not _effect(app, kind)]
        if not kinds:
            place.tell(f"it completes `{argument}` as no kind. Name one at least, {example}.")
        elif undeclared:
            what = _undeclared(undeclared[0])
            place.tell(
                f"it completes `{argument}` as {what}. Pass a kind this app declares, or a "
                f"list of them, {example}."
            )
        elif key in completed:
            place.tell(f"it completes `{key}` twice, by its name and its alias. Name it once.")
        elif key is not None:
            named = [name_of(kind) if _effect(app, kind) else kind.name for kind in kinds]
            # A kind's name that isn't text is the kind's own problem, said once.
            if all(isinstance(name, str) for name in named):
                completed[key] = sorted(set(named))
    return completed


def effect_key(effect: Effect, takes: Arguments, place: Place) -> str | None:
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
    return _text_argument(effect.key, takes, place, unknown, not_text)


def _key_argument(word: str, argument: object, takes: Arguments, place: Place) -> str | None:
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
    return _text_argument(argument, takes, place, unknown, not_text)


def _text_argument(
    argument: object, takes: Arguments, place: Place, unknown: str, not_text: str
) -> str | None:
    """The name in its schema of the argument named `argument`, by its Python name or its
    alias, or None for one it doesn't have, with the problem `unknown`. One that isn't plain
    text has the problem `not_text`."""
    if takes.schema is None:
        return None  # its arguments' own problem, said once
    properties = properties_of(takes.schema)
    key = None
    if isinstance(argument, str):
        key = ({name: name for name in properties} | takes.names).get(argument)
    if key is None:
        place.tell(unknown)
    elif not is_text_schema(properties[key], takes.schema.get("$defs")):
        place.tell(not_text)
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
