"""What a version of an app declares, by name, as its manifest says it.

A manifest comes from a sandbox: what isn't checked again before the runtime takes it is read
with care.
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Self

from cliquet.roles import handlers


@dataclass(frozen=True)
class Declared:
    """What a version of an app declares: each thing by its name, with its spec."""

    manifest: Mapping[str, Any]
    files: tuple[str, ...]
    actions: dict[str, dict[str, Any]]
    """Its actions, but for its handlers."""
    handlers: dict[str, dict[str, Any]]
    """The handlers of its inbox, which the inbox alone calls: they are none of the callers'
    actions."""
    queries: dict[str, dict[str, Any]]
    views: dict[str, dict[str, Any]]
    effects: dict[str, dict[str, Any]]
    """Its actions that also ask for something outside."""
    claimables: dict[str, dict[str, Any]]
    """The kinds of keys its agents may claim."""
    item_kinds: dict[str, dict[str, Any]]
    """The kinds of item its inbox takes."""
    completes: frozenset[str]
    """The claimables some action completes."""

    @classmethod
    def of(cls, manifest: Mapping[str, Any]) -> Self:
        """What the version of this manifest declares."""
        actions = {spec["name"]: spec for spec in manifest["actions"]}
        named = handlers(manifest)
        handling = {name: actions.pop(name) for name in named if name in actions}
        return cls(
            manifest=manifest,
            files=tuple(manifest["files"]),
            actions=actions,
            handlers=handling,
            queries={spec["name"]: spec for spec in manifest["queries"]},
            views={spec["name"]: spec for spec in manifest["views"]},
            effects={name: spec for name, spec in actions.items() if effect_key(spec)},
            claimables={spec["name"]: spec for spec in manifest.get("claimables", [])},
            item_kinds={spec["name"]: spec for spec in manifest.get("inbox", [])},
            completes=frozenset(
                name for spec in actions.values() for name in completed_claimables(spec)
            ),
        )

    @property
    def drops(self) -> frozenset[str]:
        """The claimables whose keys a claim drops when it ends: those some action completes, but
        those claimed once, the effects'. A key of one whose claim ended without a report is
        ambiguous, which the outbox lists, so it is never dropped too."""
        once = {name for name, kind in self.claimables.items() if kind.get("once")}
        return self.completes - once


def shown_claimables(
    completes: Collection[str],
    kinds: Mapping[str, Mapping[str, Any]],
    app_roles: Collection[str],
    every: bool,
    roles: Collection[str | None],
) -> set[str]:
    """The claimables whose dropped items a caller sees: of those the version `completes`,
    `every` one to the owner, else those one of their `roles` may claim, as `kinds` says."""
    if every:
        return set(completes)
    return {
        name
        for name in completes
        if any(role in claimable_roles(kinds, name, app_roles) for role in roles)
    }


def claimable_roles(
    kinds: Mapping[str, Mapping[str, Any]], name: str, app_roles: Collection[str]
) -> list[str]:
    """The roles that may claim the claimable `name`, as `kinds` declares it: every role of
    the app, `app_roles`, for one declared with no roles, and none for one not declared."""
    kind = kinds.get(name)
    if kind is None:
        return []
    roles = kind.get("roles")
    return list(app_roles if roles is None else roles)


def completes_by_argument(spec: Mapping[str, Any]) -> dict[str, list[str]]:
    """An action's `completes`, as its manifest declares it: the claimables each of its
    arguments completes, by its name in the schema. Read with care: it comes from a sandbox."""
    completes = spec.get("completes")
    if not isinstance(completes, dict):
        return {}
    return {
        str(name): [one for one in claimables if isinstance(one, str)]
        for name, claimables in completes.items()
        if isinstance(claimables, list)
    }


def effect_key(spec: Mapping[str, Any]) -> str | None:
    """The argument an effect's key is made of, by its name in the schema, as its manifest
    declares it: None for an action that isn't an effect. Read with care: it comes from a
    sandbox."""
    effect = spec.get("effect")
    key = effect.get("key") if isinstance(effect, dict) else None
    return key if isinstance(key, str) and key else None


def completed_claimables(spec: Mapping[str, Any]) -> list[str]:
    """The claimables an action completes, for any of its arguments."""
    return [one for claimables in completes_by_argument(spec).values() for one in claimables]
