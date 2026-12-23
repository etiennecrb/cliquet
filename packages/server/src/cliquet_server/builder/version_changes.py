"""What a new version of an app changes for those who use it, as the builder tells it: read from
the manifests of the two versions, one sentence each."""

from typing import Any

from cliquet.files import is_pattern

# What a publish changes when it changes nothing those who use the app see.
NO_CHANGE = "No change to the actions, queries, views, rules, roles, kinds of claim or data files."

_KINDS = (("action", "actions"), ("query", "queries"), ("view", "views"))


def manifest_changes(old: dict[str, Any] | None, new: dict[str, Any]) -> list[str]:
    """What a new version changes for those who use the app, one sentence each."""
    changes: list[str] = []
    first = old is None
    if first:
        changes.append("This is the app's first version.")
        old = {
            "actions": [],
            "queries": [],
            "views": [],
            "invariants": [],
            "roles": [],
            "files": [],
        }

    for kind, key in _KINDS:
        old_tools = _by_name(old.get(key, []))
        new_tools = _by_name(new.get(key, []))
        for name, tool in new_tools.items():
            what = _what(kind, tool)
            if name not in old_tools:
                keyed = f", keyed by {by}" if (by := _effect_key(tool)) else ""
                changes.append(f"New {what} {name}{keyed}, for {_roles(tool.get('roles'))}.")
                continue
            was = old_tools[name]
            if tool.get("input_schema") != was.get("input_schema"):
                changes.append(f"The arguments of {what} {name} changed.")
            if kind != "view" and tool.get("output_schema") != was.get("output_schema"):
                changes.append(f"The result of {what} {name} changed.")
            if tool.get("roles") != was.get("roles"):
                changes.append(
                    f"{what.capitalize()} {name} is now for {_roles(tool.get('roles'))}. "
                    f"It was for {_roles(was.get('roles'))}."
                )
            # A version from before claims has no `claims`: its actions claimed nothing.
            if tool.get("claims") != was.get("claims"):
                changes.append(
                    f"{what.capitalize()} {name} now claims {_claimed(tool.get('claims'))}. "
                    f"It claimed {_claimed(was.get('claims'))}."
                )
            # Nor `completes`, before completions: its actions completed nothing.
            if tool.get("completes") != was.get("completes"):
                changes.append(
                    f"{what.capitalize()} {name} now completes "
                    f"{_completed(tool.get('completes'))}. "
                    f"It completed {_completed(was.get('completes'))}."
                )
            # Nor `effect`, before effects: none of its actions was one.
            change = _effect_change(name, _effect_key(was), _effect_key(tool))
            if change is not None:
                changes.append(change)
        for name, tool in old_tools.items():
            if name not in new_tools:
                changes.append(f"Removed {_what(kind, tool)} {name}.")

    # An effect's own kind of claim is said with the effect, but for how long its claim lasts,
    # and an inbox kind's with the kind.
    old_kinds, new_kinds = old.get("claimables", []), new.get("claimables", [])
    changes += _claim_kind_changes(
        [one for one in old_kinds if not one.get("once") and not one.get("inbox")],
        [one for one in new_kinds if not one.get("once") and not one.get("inbox")],
    )
    changes += _effect_length_changes(old_kinds, new_kinds)
    changes += _inbox_changes(old.get("inbox", []), new.get("inbox", []))

    old_rules = _by_name(old.get("invariants", []))
    new_rules = _by_name(new.get("invariants", []))
    for name, rule in new_rules.items():
        if name not in old_rules:
            changes.append(f"New rule: {rule.get('description', '')}.")
        elif rule.get("description", "") != old_rules[name].get("description", ""):
            changes.append(
                f"Rule reworded: {rule.get('description', '')}. "
                f"It was: {old_rules[name].get('description', '')}."
            )
    for name, rule in old_rules.items():
        if name not in new_rules:
            changes.append(
                f"Removed rule: {rule.get('description', '')}. Changes it refused will now pass."
            )

    if not first:
        old_roles = old.get("roles", [])
        new_roles = new.get("roles", [])
        for role in new_roles:
            if role not in old_roles:
                changes.append(f"New role {role}.")
        for role in old_roles:
            if role not in new_roles:
                changes.append(f"Removed role {role}.")

        old_files = old.get("files", [])
        new_files = new.get("files", [])
        for name in new_files:
            if name not in old_files:
                what = "data files matching" if is_pattern(name) else "data file"
                changes.append(f"New {what} {name}.")
        for name in old_files:
            if name not in new_files:
                what = "the files matching " if is_pattern(name) else ""
                changes.append(f"The app no longer keeps {what}{name}.")

    if first:
        return changes
    if not changes:
        return [NO_CHANGE]
    return changes


def _claim_kind_changes(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[str]:
    """What a version changes in the kinds of claim the app declares, one sentence each."""
    changes = []
    old_kinds, new_kinds = _by_name(old), _by_name(new)
    for name, kind in new_kinds.items():
        if name not in old_kinds:
            changes.append(f"New kind of claim {name}, for {_roles(kind.get('roles'))}.")
            continue
        was = old_kinds[name]
        if kind.get("description") != was.get("description"):
            changes.append(f"The description of kind of claim {name} changed.")
        if kind.get("roles") != was.get("roles"):
            changes.append(
                f"Kind of claim {name} is now for {_roles(kind.get('roles'))}. "
                f"It was for {_roles(was.get('roles'))}."
            )
        if _lengths(kind) != _lengths(was):
            changes.append(
                f"A claim of kind {name} now lasts {_lengths(kind)}. It lasted {_lengths(was)}."
            )
    for name in old_kinds:
        if name not in new_kinds:
            changes.append(
                f"Removed kind of claim {name}. Its live claims end on time, and can't be renewed."
            )
    return changes


def _inbox_changes(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[str]:
    """What a version changes in the kinds of item the app's inbox takes, one sentence each."""
    changes = []
    old_kinds, new_kinds = _by_name(old), _by_name(new)
    for name, kind in new_kinds.items():
        if name not in old_kinds:
            handled = f", handled by {handler}" if (handler := kind.get("handler")) else ""
            changes.append(
                f"New inbox kind {name}, added by {_roles(kind.get('add'))}, "
                f"for {_roles(kind.get('roles'))}{handled}."
            )
            continue
        was = old_kinds[name]
        changed = [
            f"{what} {_inbox_value(key, kind.get(key))} (was {_inbox_value(key, was.get(key))})"
            for key, what in _INBOX_FIELDS
            if kind.get(key) != was.get(key)
        ]
        if kind.get("description") != was.get("description"):
            changed.append("its description")
        if changed:
            changes.append(f"Inbox kind {name} changed: {', '.join(changed)}.")
    for name in old_kinds:
        if name not in new_kinds:
            changes.append(f"Removed inbox kind {name}.")
    return changes


# An inbox kind's fields a change names, each with the words that come before its value.
_INBOX_FIELDS = (
    ("add", "added by"),
    ("roles", "for"),
    ("wait_minutes", "waits"),
    ("handler", "handled by"),
)


def _inbox_value(key: str, value: Any) -> str:
    """An inbox kind's field as a change says it."""
    if key == "wait_minutes":
        return f"{value} minutes"
    if key == "handler":
        return value or "no action"
    return _roles(value)


def _what(kind: str, tool: dict[str, Any]) -> str:
    """What a tool is, as a change names it: an effect, or its kind."""
    return "effect" if _effect_key(tool) else kind


def _effect_key(tool: dict[str, Any]) -> str | None:
    """The argument an effect is keyed by, or None for any other tool."""
    effect = tool.get("effect")
    return effect.get("key") if isinstance(effect, dict) else None


def _effect_change(name: str, old: str | None, new: str | None) -> str | None:
    """What a version changes in whether an action is an effect, and in its key, or None."""
    if old == new:
        return None
    if old is None:
        return f"Action {name} is now an effect, keyed by {new}."
    if new is None:
        return f"Action {name} is no longer an effect: a call asks for nothing outside."
    return f"Effect {name} is now keyed by {new}. It was keyed by {old}."


def _effect_length_changes(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> list[str]:
    """How much longer, or shorter, a claim on each effect kept lasts, one sentence each."""
    old_kinds = _by_name([one for one in old if one.get("once")])
    return [
        f"A claim on effect {name} now lasts {_lengths(kind)}. "
        f"It lasted {_lengths(old_kinds[name])}."
        for name, kind in _by_name([one for one in new if one.get("once")]).items()
        if name in old_kinds and _lengths(kind) != _lengths(old_kinds[name])
    ]


def _lengths(kind: dict[str, Any]) -> str:
    return f"{kind.get('minutes')} minutes, {kind.get('max_minutes')} at most"


def _claimed(claims: dict[str, str] | None) -> str:
    if not claims:
        return "nothing"
    return ", ".join(f"{argument} as {kind}" for argument, kind in claims.items())


def _completed(completes: dict[str, list[str]] | None) -> str:
    if not completes:
        return "nothing"
    return ", ".join(
        f"{argument} as {' and '.join(kinds)}" for argument, kinds in completes.items()
    )


def _by_name(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in items}


def _roles(roles: list[str] | None) -> str:
    return ", ".join(roles) if roles else "everyone"
