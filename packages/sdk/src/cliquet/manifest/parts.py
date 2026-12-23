"""What every part of an app's definition has: where it is, its name and its roles."""

from collections.abc import Callable
from typing import Any

from cliquet.app import App
from cliquet.errors import Problem


def name_of(fn: Callable[..., Any]) -> str:
    """The name of one of the app's functions."""
    return getattr(fn, "__name__", repr(fn))


def where_is(fn: Callable[..., Any], file: str) -> str:
    """Where a function of the app is, as a problem says it: its file, line and name."""
    code = getattr(fn, "__code__", None)
    line = f":{code.co_firstlineno}" if code else ""
    return f"{file}{line} {name_of(fn)}"


def _effective_roles(app: App, roles: tuple[str, ...] | None) -> list[str] | None:
    """The roles that may use a function. None means anyone: the app declares no roles."""
    if not app.roles:
        return None
    if roles is None:
        return list(app.roles) if len(app.roles) == 1 else []
    return [r for r in app.roles if r in roles]


def roles_of(
    app: App, roles: tuple[str, ...] | None, where: str, problems: list[Problem]
) -> list[str] | None:
    """The roles that may use a part of the app, of the `roles` it was given, in the app's
    order. None means anyone: the app declares no roles."""
    if not app.roles:
        if roles is not None:
            message = "the app declares no roles. Declare them in App(roles=[...]) or drop roles="
            problems.append(Problem(where, message))
        return None
    if roles is None:
        if len(app.roles) > 1:
            message = (
                f"the app has several roles ({', '.join(app.roles)}). "
                "Say which may use it with roles=[...]"
            )
            problems.append(Problem(where, message))
        return _effective_roles(app, roles)
    if not roles:
        problems.append(Problem(where, "roles=[] lets nobody use it. Name at least one role."))
    for role in roles:
        if role not in app.roles:
            message = f"role {role!r} is not declared in App (roles: {', '.join(app.roles)})"
            problems.append(Problem(where, message))
    return _effective_roles(app, roles)


def repeated(names: list[str]) -> list[str]:
    """The names given more than once, each once, sorted."""
    return sorted({name for name in names if names.count(name) > 1})
