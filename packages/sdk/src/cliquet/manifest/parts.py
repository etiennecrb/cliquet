"""What every part of an app's definition has: its place in the file, where its problems are
told, its name and its roles."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from cliquet.app import App
from cliquet.errors import Problem


@dataclass(frozen=True)
class Place:
    """A part of the app's file, such as one of its functions, and where its problems are told.
    Made from the file's name alone, it is the file as a whole."""

    file: str
    # What a problem says after the file's name: a function's line and name, or a kind's name.
    part: str = ""
    # Every problem told so far, in order, whatever its place: the places of a file share them.
    problems: list[Problem] = field(default_factory=list)

    def tell(self, problem: str) -> None:
        """Keep a problem found here."""
        self.problems.append(Problem(f"{self.file}{self.part}", problem))

    def whole(self) -> Place:
        """The file as a whole, for a problem that no part of it has alone."""
        return replace(self, part="")

    def function(self, fn: Callable[..., Any]) -> Place:
        """One of the file's functions, by its line and its name."""
        code = getattr(fn, "__code__", None)
        line = f":{code.co_firstlineno}" if code else ""
        return replace(self, part=f"{line} {name_of(fn)}")

    def declared(self, what: str, name: object) -> Place:
        """A thing the file declares by `name`, such as a kind of claim, whatever the name is."""
        return replace(self, part=f" {what} {name!r}")


def name_of(fn: Callable[..., Any]) -> str:
    """The name of one of the app's functions."""
    return getattr(fn, "__name__", repr(fn))


def roles_of(app: App, roles: tuple[str, ...] | None, place: Place) -> list[str] | None:
    """The roles that may use a part of the app, of the `roles` it was given, in the app's
    order. None means anyone: the app declares no roles."""
    if not app.roles:
        if roles is not None:
            place.tell("the app declares no roles. Declare them in App(roles=[...]) or drop roles=")
        return None
    if roles is None:
        if len(app.roles) == 1:
            return list(app.roles)
        place.tell(
            f"the app has several roles ({', '.join(app.roles)}). "
            "Say which may use it with roles=[...]"
        )
        return []
    if not roles:
        place.tell("roles=[] lets nobody use it. Name at least one role.")
    for role in roles:
        if role not in app.roles:
            place.tell(f"role {role!r} is not declared in App (roles: {', '.join(app.roles)})")
    return [role for role in app.roles if role in roles]


def repeated(names: list[str]) -> list[str]:
    """The names given more than once, each once, sorted."""
    return sorted({name for name in names if names.count(name) > 1})
