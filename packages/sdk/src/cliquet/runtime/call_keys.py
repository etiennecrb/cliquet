"""The keys a call works on, which its arguments make: those it claims, those it completes,
and that of the effect it asks for. And what a change does to keys, once it is kept."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Self

from cliquet import claim_rules
from cliquet import claims as cl
from cliquet.errors import AppFailed
from cliquet.outcomes import Refusal
from cliquet.tools import listed

from .declared import completes_by_argument, effect_key


@dataclass(frozen=True)
class Claiming:
    """What a call of an action that claims arguments claims, and under which claims: the kinds
    of its claimed arguments, by their names in its schema, the claims it passes, and of those,
    the ones `given` from earlier programs, each of which must be the caller's own and live."""

    kinds: Mapping[str, str]
    passed: frozenset[str]
    given: frozenset[str] = frozenset()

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


@dataclass(frozen=True)
class Reliance:
    """The claims a call that claims arguments relies on, `relied`, each with the keys it holds
    for it, and the keys nobody held, `unheld`."""

    relied: dict[str, list[str]] = field(default_factory=dict)
    unheld: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Completing:
    """What a call completes: the claimables of each of its completing arguments, by its name in
    its action's schema, and the claims it passes, from which a completed key goes once its
    change is kept, when the caller took them. A handler's call completes the key of the inbox
    item it applies, its `items`, whatever its arguments."""

    claimables: Mapping[str, list[str]]
    passed: frozenset[str] = frozenset()
    items: tuple[str, ...] = ()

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


@dataclass(frozen=True)
class Asking:
    """What a call of an effect asks for: the effect, by its name, the argument its key is made
    of, and the keys `pending` in the change it is part of, which it answers if it asks again,
    and those `freed` by an undo in that change, which it may ask again."""

    effect: str
    argument: str
    pending: frozenset[str] = frozenset()
    freed: frozenset[str] = frozenset()
    # Whether a call on its own, kept on HEAD, claims what it asks for its caller.
    claim: bool = False

    def key(self, values: Mapping[str, Any]) -> str | None:
        """The key the argument's `values` make, `<effect>:<value>`: None for one no key may
        end with."""
        value = values.get(self.argument)
        return f"{self.effect}:{value}" if claim_rules.is_key_value(value) else None

    def sent_key(self, arguments: Mapping[str, Any]) -> str | None:
        """The key the argument's value as sent makes, without the spaces at its ends, which
        no key's value has: what a call is answered by before it runs. Its body runs, then is
        answered as its value was validated, only when a validation changes it otherwise."""
        value = arguments.get(self.argument)
        return self.key({self.argument: value.strip() if isinstance(value, str) else value})


@dataclass(frozen=True)
class CallKeys:
    """What a call does with the keys its arguments make: `claiming`, `completing` and `asking`,
    each None for an action that doesn't, and all of them for a change that is no call."""

    claiming: Claiming | None = None
    completing: Completing | None = None
    asking: Asking | None = None
    arguments: tuple[str, ...] = ()
    """The arguments whose values make keys, by their names in the action's schema: the engine
    gives their values once validated (`claim_rules.key_arguments`)."""

    @classmethod
    def of(
        cls,
        spec: Mapping[str, Any],
        *,
        passed: frozenset[str],
        given: frozenset[str],
        claim_effects: bool = False,
    ) -> Self:
        """What a call of the action of `spec` does with its keys, passing the claims `passed`,
        of which `given` came from earlier programs. With `claim_effects`, a call on its own
        claims what it asks for its caller."""
        kinds = spec.get("claims")
        claimables = completes_by_argument(spec)
        argument = effect_key(spec)
        return cls(
            Claiming(kinds, passed, given) if kinds else None,
            Completing(claimables, passed) if claimables else None,
            None if argument is None else Asking(spec["name"], argument, claim=claim_effects),
            tuple(claim_rules.key_arguments(spec)),
        )

    @property
    def passed(self) -> frozenset[str]:
        """The claims from which a key the call completes goes, when the caller took them."""
        return frozenset() if self.completing is None else self.completing.passed

    def within(self, pending: Collection[str], freed: Collection[str]) -> Self:
        """The same for a call in a change where the effects of the keys `pending` are asked
        already, and the keys `freed` were freed."""
        if self.asking is None:
            return self
        asking = replace(
            self.asking,
            pending=self.asking.pending.union(pending),
            freed=self.asking.freed.union(freed),
        )
        return replace(self, asking=asking)

    def values(
        self, label: str, sent: dict[str, Any], validated: dict[str, str] | None
    ) -> dict[str, str]:
        """The values of the arguments that make keys, as the engine gave them once it
        `validated` them, for a call of `label` that `sent` its arguments: none for one that
        makes no key of them. Raises `AppFailed` for values that can't be trusted."""
        if self.claiming is not None:
            missing = f"values for the arguments {label} claims"
        elif self.completing is not None and self.completing.claimables:
            missing = f"values for the arguments {label} completes"
        elif self.asking is not None:
            missing = f"value for the argument {label}'s key is of"
        else:
            return {}
        covered = claim_rules.validated_values_cover(validated, self.arguments, sent)
        if validated is None or not covered:
            raise AppFailed(f"the engine gave no {missing}")
        return validated


@dataclass(frozen=True)
class Marks:
    """What a change does to keys, as its commit says it, which counts once it is kept on HEAD:
    those it completes, the effects it asks for, each `{"key", "effect", "arguments"}`, and the
    keys its undos free, each with the commit that asked for it."""

    completed: list[str] = field(default_factory=list)
    asked: list[dict[str, Any]] = field(default_factory=list)
    freed: dict[str, str] = field(default_factory=dict)
