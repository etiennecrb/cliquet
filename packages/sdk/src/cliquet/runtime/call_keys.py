"""The keys a call works on, which its arguments make: those it claims, those it completes,
and that of the effect it asks for."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from cliquet import claim_rules
from cliquet import claims as cl
from cliquet.tools import listed
from cliquet.worker import Refusal


@dataclass
class Claiming:
    """What a call of an action that claims arguments works on, and under which claims: the
    kinds of its claimed arguments, by their names in its schema, its arguments as sent, the
    claims it passes, and of those, the ones `given` from earlier programs, each of which must
    be the caller's own and live.

    Its check fills `relied`: each claim the call relied on, with the keys it holds for it,
    and `unheld`: the keys nobody held.
    """

    kinds: dict[str, str]
    # The arguments whose values make keys, by their names in its schema: those it claims,
    # those it completes and an effect's key, which the engine gives the values of too.
    keyed: list[str]
    arguments: dict[str, Any]
    passed: frozenset[str]
    given: frozenset[str] = frozenset()
    relied: dict[str, list[str]] = field(default_factory=dict)
    unheld: list[str] = field(default_factory=list)

    def keys(self, values: Mapping[str, Any]) -> list[str]:
        """The keys the claimed arguments' `values` make, each `<kind>:<value>`: none for one
        missing, or that isn't text, which the action's own check refuses, nor for one no key
        may end with (`unkeyed`)."""
        return [
            f"{kind}:{values[name]}"
            for name, kind in self.kinds.items()
            if claim_rules.is_key_value(values.get(name))
        ]

    def unkeyed(self, values: Mapping[str, Any]) -> Refusal | None:
        """The refusal of a call whose claimed argument's validated text no key may end with,
        so no claim could ever hold it: None when there is none."""
        wrong = [
            f"{name} {cl.shown(values[name])}"
            for name in self.kinds
            if isinstance(values.get(name), str) and not claim_rules.is_key_value(values[name])
        ]
        if not wrong:
            return None
        return Refusal(
            message=f"{listed(wrong)} can't be claimed as given: a key's value is "
            f"{claim_rules.KEY_VALUE_TEXT}. Nothing was changed: give it in that form."
        )


@dataclass
class Asking:
    """What a call of an effect asks for: the effect, by its name, the argument its key is
    made of, the arguments whose values the engine gives (`claim_rules.key_arguments`), its
    arguments as sent, and the keys `pending` in the change it is part of, which it answers if
    it asks again, and those `freed` by an undo in that change, which it may ask again."""

    effect: str
    argument: str
    keyed: list[str]
    arguments: dict[str, Any]
    pending: set[str] = field(default_factory=set)
    freed: set[str] = field(default_factory=set)
    # Whether a call on its own, kept on HEAD, claims what it asks for its caller.
    claim: bool = False

    def key(self, values: Mapping[str, Any]) -> str | None:
        """The key the argument's `values` make, `<effect>:<value>`: None for one no key may
        end with."""
        value = values.get(self.argument)
        return f"{self.effect}:{value}" if claim_rules.is_key_value(value) else None

    def sent_key(self) -> str | None:
        """The key the argument's value as sent makes, without the spaces at its ends, which
        no key's value has: what a call is answered by before it runs. Its body runs, then is
        answered as its value was validated, only when a validation changes it otherwise."""
        value = self.arguments.get(self.argument)
        return self.key({self.argument: value.strip() if isinstance(value, str) else value})


@dataclass
class Completing:
    """What a call of an action that completes arguments completes: the claimables of each of
    its completing arguments, by its name in its schema, the arguments whose values the engine
    gives (`claim_rules.key_arguments`), its arguments as sent, and the claims it passes, from
    which a completed key goes once its change is kept, when the caller took them. A handler's
    call completes the key of the inbox item it applies, its `items`, whatever its arguments."""

    claimables: dict[str, list[str]]
    keyed: list[str]
    arguments: dict[str, Any]
    passed: frozenset[str] = frozenset()
    items: list[str] = field(default_factory=list)

    def keys(self, values: Mapping[str, Any]) -> list[str]:
        """The keys the completing arguments' validated `values` make, each
        `<claimable>:<value>`: none for one left out, or whose value no claim can hold. Then
        its `items`."""
        keys: list[str] = []
        for name, claimables in self.claimables.items():
            value = values.get(name)
            if claim_rules.is_key_value(value):
                keys += [f"{claimable}:{value}" for claimable in claimables]
        return list(dict.fromkeys([*keys, *self.items]))
