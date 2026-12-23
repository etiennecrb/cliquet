"""What a caller with a role may use of an app, by the app's manifest."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Access:
    """What a caller's role may use of the app's actions, queries and views, by name, with
    their manifest, and the kinds of claim it may take. `claims` says whether the app declares
    any kind, `completes` whether any of its actions completes one, so that it lists what was
    dropped, `effects` whether any of its actions is an effect, so that it has an outbox,
    `inbox` whether it declares a kind of item, so that it has an inbox, and `owner` whether
    the caller is the app's owner, who may release any claim.

    `adds` holds the kinds of item the caller may add to the inbox, and `handles` those it may
    read, claim and complete, by name, with their manifest: every kind for the owner. A kind's
    handler, which only the inbox calls, is none of the caller's actions."""

    actions: dict[str, dict[str, Any]]
    queries: dict[str, dict[str, Any]]
    views: dict[str, dict[str, Any]]
    kinds: dict[str, dict[str, Any]] = field(default_factory=dict)
    claims: bool = False
    owner: bool = False
    completes: bool = False
    effects: bool = False
    inbox: bool = False
    adds: dict[str, dict[str, Any]] = field(default_factory=dict)
    handles: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def writes(self) -> bool:
        """Whether the role may call an action, and so use transactions."""
        return bool(self.actions)

    @property
    def releases(self) -> bool:
        """Whether the caller may release claims: those it takes, or as the app's owner,
        anyone's."""
        return bool(self.kinds) or (self.claims and self.owner)


def access(manifest: dict[str, Any], role: str | None, *, owner: bool = False) -> Access:
    """What a caller with `role` may use of the app whose manifest this is: `owner` says the
    caller is the app's owner."""

    def usable(kind: str) -> dict[str, dict[str, Any]]:
        return {
            spec["name"]: spec
            for spec in manifest.get(kind, [])
            if spec["roles"] is None or role in spec["roles"]
        }

    # Of every action, not only the role's: a role that only reads may act on what was dropped.
    completes = any(spec.get("completes") for spec in manifest.get("actions", []))
    effects = any(isinstance(spec.get("effect"), dict) for spec in manifest.get("actions", []))
    inbox = manifest.get("inbox", [])
    # A kind's handler is called by the inbox alone, as the caller that added an item.
    handled = handlers(manifest)
    actions = {name: spec for name, spec in usable("actions").items() if name not in handled}

    def inbox_kinds(word: str) -> dict[str, dict[str, Any]]:
        return {kind["name"]: kind for kind in inbox if owner or role in kind[word]}

    return Access(
        actions=actions,
        queries=usable("queries"),
        views=usable("views"),
        kinds=usable("claimables"),
        claims=bool(manifest.get("claimables")),
        owner=owner,
        completes=completes,
        effects=effects,
        inbox=bool(inbox),
        adds=inbox_kinds("add"),
        handles=inbox_kinds("roles"),
    )


def handlers(manifest: Mapping[str, Any]) -> set[str]:
    """The actions that handle a kind of item of the app's inbox, by name: only the inbox
    calls them, so they are no caller's function."""
    return {kind["handler"] for kind in manifest.get("inbox", []) if kind.get("handler")}


class NoSuchRole(ValueError):
    """A role that isn't one of the app's. The message says which roles it has."""

    @property
    def sentence(self) -> str:
        """The message as a sentence of its own, with its capital and full stop. The role
        names in it keep their case."""
        text = str(self)
        return f"{text[:1].upper()}{text[1:]}."


def app_role(manifest: dict[str, Any], role: str | None) -> str | None:
    """`role`, if a caller of the app whose manifest this is may act with it: one of its
    roles, or None for an app without roles. Raises `NoSuchRole` otherwise."""
    roles = manifest["roles"]
    if not roles:
        if role is not None:
            raise NoSuchRole(f"the app has no roles, so not {role}: use - for the role")
        return None
    if role not in roles:
        raise NoSuchRole(f"the app has no role {role or '-'}. Its roles are: {', '.join(roles)}")
    return role
