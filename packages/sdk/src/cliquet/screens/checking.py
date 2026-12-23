"""The state of one check of a screen for one role, which every part of the check shares."""

from collections.abc import Iterable
from typing import Any

from cliquet import icons, json_schema, tools, vocabulary
from cliquet.roles import access, handlers
from cliquet.words import listed

# How many unknown classes of one screen get a "did you mean": the hint costs a search of every
# class, and a screen a sandbox made up may hold thousands.
_HINTS = 20
# How many problems a check tells, and what it says when there are others: each one quotes its
# element, so a short screen could make the server write a hundred times its size.
_MOST_PROBLEMS = 200
_MORE_PROBLEMS = f"the screen has more problems than these {_MOST_PROBLEMS}: fix these first."


class Checking:
    """One check of one screen for one role: what it found, and the tools it calls."""

    def __init__(self, manifest: dict[str, Any], role: str | None, view: str) -> None:
        self.role = role
        self.view = view
        self.usable = access(manifest, role)
        self.views = {spec["name"] for spec in manifest["views"]}
        # A kind's handler is no caller's: a form naming it names an action the app lacks.
        self.actions = {spec["name"] for spec in manifest["actions"]} - handlers(manifest)
        self.queries = {spec["name"] for spec in manifest["queries"]}
        # Each action's input schema, whichever role may call it.
        self.inputs = {spec["name"]: spec["input_schema"] for spec in manifest["actions"]}
        # Each problem once, in the order found.
        self.problems: dict[str, None] = {}
        self.called: dict[str, dict[str, Any]] = {}
        # The icons the screen's grids draw for their actions, beside those its tree names.
        self.drawn: set[str] = set()
        self._classes: dict[str, str | None] = {}
        self._icons: dict[str, str] = {}
        self._hinted = 0

    def tell(self, *problems: str) -> None:
        """Keep each problem, up to the last one a check tells."""
        for problem in problems:
            if len(self.problems) < _MOST_PROBLEMS:
                self.problems[problem] = None
            elif problem not in self.problems:
                self.problems[_MORE_PROBLEMS] = None

    def usable_action(self, name: str) -> dict[str, Any] | None:
        """The action `name` as the screen's tools list it, if the role may call it, else
        None."""
        spec = self.usable.actions.get(name)
        if spec is None:
            return None
        # What the renderer reads of the result for data-then-result: its fields, or the whole
        # value as `result`. It never guesses from the value.
        offers = json_schema.result_fields(spec.get("output_schema"))
        shape = None if offers is None else "value" if offers[1] else "fields"
        return {"kind": "action", "input": spec["input_schema"], "result": shape}

    def action(self, name: str) -> dict[str, Any] | None:
        """The action `name` as a form may call it, or None with a problem. A form calls
        actions only: what a query answers, the view itself lays out."""
        entry = self.usable_action(name)
        if entry is not None:
            self.called[name] = entry
            return entry
        if name in self.views:
            why = f'{name} is a view. Open it with data-view="{name}".'
        elif name in self.queries:
            why = (
                f"{name} is a query, and what a form calls shows nobody its answer. Call the "
                "query in the view and lay its answer out; a form with data-view lays the view "
                "out again with the arguments it needs."
            )
        elif name in tools.BUILT_IN:
            why = (
                f"a form calls the actions of its own app only. {name} is one of the built-ins "
                "every app gives an agent."
            )
        elif name in self.actions and self.role is None:
            why = f"the app's callers can't use {name}. Take the form out."
        elif name in self.actions:
            why = (
                f"the role {self.role!r} may open this view but not use {name}. Lay the form "
                "out only for the roles that may, with {% if %}."
            )
        else:
            choices = listed(sorted(self.usable.actions)) or "no action"
            why = f"the app has no action {name}. This role may call {choices}."
        self.tell(f'data-call="{name}": {why}')
        return None

    def usable_view(self, name: str) -> dict[str, Any] | None:
        """The view `name` as the screen's tools list it, if the role may open it, else None."""
        spec = self.usable.views.get(name)
        return None if spec is None else {"kind": "view", "input": spec["input_schema"]}

    def open_view(self, name: str) -> dict[str, Any] | None:
        """The view `name` as a form or a link may lay it out, or None with a problem."""
        entry = self.usable_view(name)
        if entry is not None:
            self.called[name] = entry
            return entry
        if name in self.views:
            self.tell(
                f'data-view="{name}": the role {self.role!r} may not open {name}. Lay the link '
                "out only for the roles that may."
            )
        else:
            self.tell(
                f'data-view="{name}": the app has no view {name}. Its views are '
                f"{listed(sorted(self.views))}."
            )
        return None

    def class_problem(self, name: str) -> str | None:
        """Why a class can't be used, worked out once per class of the screen."""
        if name not in self._classes:
            problem = vocabulary.class_problem(name, hint=self._hinted < _HINTS)
            self._hinted += problem is not None
            self._classes[name] = problem
        return self._classes[name]

    def icon_problem(self, name: str) -> str:
        """Why `name` isn't one of Cliquet's icons, worked out once per name of the screen."""
        if name not in self._icons:
            hint = icons.suggestion(name) if self._hinted < _HINTS else ""
            self._hinted += 1
            self._icons[name] = (
                f"data-icon=\"{name[:60]}\" isn't one of Cliquet's icons.{hint} Find one with "
                "builder.find_icons(text), by a word for what it stands for, such as delete, plus "
                "or money."
            )
        return self._icons[name]


def arguments_text(names: Iterable[str]) -> str:
    """The arguments a function takes, as a refusal lists them."""
    return listed(sorted(names)) or "no arguments"
