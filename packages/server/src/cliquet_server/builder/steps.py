"""The builder's steps: one table, `STEPS`, that gives each its name, its typed arguments, one
line on what it does and whether it runs in the owner's sandbox.

A program's `builder` namespace is made from it (`programs`): `Step.signature` and
`Step.arguments` say what each function takes, and `Step.given` checks a call's arguments in
plain words. A step runs for the owner's login and one of their apps, as `Step.run` does, after
`admit` let it into the sandbox.
"""

import inspect
from collections.abc import Callable
from dataclasses import dataclass
from types import FunctionType
from typing import Annotated, Any, Literal, get_type_hints

from pydantic import BaseModel, ConfigDict, Field, create_model
from pydantic import ValidationError as PydanticValidationError

from cliquet.arguments import wrong_arguments
from cliquet.execution import by_position
from cliquet.limits import MAX_QUERY_ANSWER, amount_text
from cliquet.screenshot import Theme
from cliquet.tools import MAX_APP_NAME
from cliquet.words import listed
from cliquet_server.apps import Apps
from cliquet_server.arguments import Role
from cliquet_server.limiter import Limited, Limits, logged, why_runs

from .core import Builder
from .edits import Edit
from .errors import BuilderError

# The arguments several steps share. A path is one `check_path` takes.
DraftPath = Annotated[
    str, Field(description="app.py, instructions.md, tests/<name>.py, migrate.py or data/<name>.")
]
View = Annotated[str, Field(description="A view's name.")]
# Marks an argument a call must give though it has a default, which only keeps the arguments
# in the order a call reads them: edit_file's `new`, after `old`.
NEEDED = "needed"
# A click's steps, as the views guide tells them.
CLICKS = (
    'Each is {"click": label}, {"fill": label, "with": text}, '
    '{"choose": label, "option": text} or {"wait": ms}.'
)

# What a step works on, in the order the table lists them.
Part = Literal["the app", "the draft's files", "its checks", "its preview", "what a view may use"]


class WrongArguments(BuilderError):
    """A step called with arguments it doesn't take: the message says which, and what it
    takes."""


@dataclass(frozen=True)
class Step:
    """One of the builder's steps: `builder.<name>(...)` in a program."""

    name: str
    part: Part
    # One line on what it does, which the stubs and `build_app`'s description give.
    does: str
    # What it takes, after the owner's login and the app: one field each, in order.
    arguments: type[BaseModel]
    # Runs it: `run(builder, login, app, **arguments)`, in a worker thread.
    run: Callable[..., Any]
    # Whether it runs in the owner's sandbox, long enough to count against its runs per hour:
    # it prepares the draft, runs its tests, starts its preview, or draws in the sandbox's
    # browser. Such a step is refused once the month's sandbox time is used.
    sandbox: bool
    # Whether it acts on one app. One that doesn't, such as find_icons, takes none.
    on_app: bool
    # Whether `run` also takes `group`, by name: the group a token limited to one builds for,
    # or None. The program never gives it.
    for_group: bool = False

    def by_position(self) -> int:
        """How many of its arguments, the first ones, a call may give by position, as
        `by_position` says. The rest are by name only."""
        fields = self.arguments.model_fields.values()
        return by_position([field.is_required() for field in fields])

    def signature(self) -> str:
        """How a list names it: its arguments, each optional one with its default."""
        parts = [
            name if field.is_required() else f"{name}={field.default!r}"
            for name, field in self.arguments.model_fields.items()
        ]
        return f"{self.name}({', '.join(parts)})"

    def schema(self) -> dict[str, Any]:
        """What it takes as a JSON Schema: each argument's type, default and description,
        without the titles pydantic adds, as `build_app`'s edits list them."""
        schema = self.arguments.model_json_schema()
        del schema["title"]
        for one in schema["properties"].values():
            one.pop("title", None)
        if self.needed():
            schema["required"] = list(self.needed())
        return schema

    def needed(self) -> tuple[str, ...]:
        """The arguments a call must give, in order: those without a default, and those
        marked `NEEDED`."""
        return tuple(
            name
            for name, field in self.arguments.model_fields.items()
            if field.is_required() or NEEDED in field.metadata
        )

    def given(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """The arguments, checked against what it takes, or `WrongArguments` saying in plain
        words what is wrong with them and what it takes."""
        try:
            checked = self.arguments.model_validate(arguments)
        except PydanticValidationError as error:
            fields = self.arguments.model_fields
            takes = {name: field.description for name, field in fields.items()}
            errors = error.errors(include_url=False)
            text = wrong_arguments(self.name, errors, takes, arguments)
            if not any(one["type"] == "extra_forbidden" for one in errors):
                text += f"\n{self.name} takes {listed(list(takes)) if takes else 'no arguments'}."
            raise WrongArguments(text) from None
        return {name: getattr(checked, name) for name in self.arguments.model_fields}


STEPS: dict[str, Step] = {}
"""The steps a program calls as `builder.<name>(...)`, in the table's order."""


def _step(
    part: Part, does: str, *, sandbox: bool = False, on_app: bool = True
) -> Callable[[FunctionType], FunctionType]:
    """Add the function to `STEPS`, named after it, taking the arguments of its signature
    after the builder, the login and the app, but for `group`, keyword-only, which the run
    gives."""

    def added(function: FunctionType) -> FunctionType:
        name = function.__name__
        hints = get_type_hints(function, include_extras=True)
        fields: dict[str, Any] = {}
        parameters = list(inspect.signature(function).parameters.values())[3:]
        for parameter in parameters:
            if parameter.kind is inspect.Parameter.KEYWORD_ONLY:
                continue
            default = ... if parameter.default is inspect.Parameter.empty else parameter.default
            fields[parameter.name] = (hints[parameter.name], default)
        arguments = create_model(name, __config__=ConfigDict(extra="forbid"), **fields)
        for_group = any(parameter.name == "group" for parameter in parameters)
        STEPS[name] = Step(name, part, does, arguments, function, sandbox, on_app, for_group)
        return function

    return added


def admit(apps: Apps, limits: Limits | None, login: str, *, runs: bool) -> None:
    """Let one call into the owner's sandbox, or raise `BuilderError` saying why not: the
    month's sandbox time is used, or, for one that `runs` long, too many ran in the hour."""
    over = apps.over_budget(login)
    if over is not None:
        raise BuilderError(str(over))
    if runs and limits is not None:
        try:
            # The key the builder's runs were always counted under.
            limits.sandbox_runs.take(f"sandbox the builder {login}")
        except Limited as refusal:
            logged(refusal, limits.logged)
            raise BuilderError(why_runs(refusal)) from None


def admit_try(builder: Builder, limits: Limits | None, login: str, app: str) -> None:
    """Let a try on the app's preview, such as a call of one of its actions, into the owner's
    sandbox: a run when no preview runs, as the try then starts one, as restart_preview does."""
    starts = builder.previews.find(login, app) is None
    admit(builder.apps, limits, login, runs=starts)


# The app


@_step(
    "the app",
    f"Start a new app from the small template. Its name, such as reading-list, has at most "
    f"{MAX_APP_NAME} lower case letters, digits, - or _.",
)
def create(builder: Builder, login: str, app: str, *, group: str | None = None) -> dict[str, Any]:
    return builder.create_app(login, app, group=group)


@_step(
    "the app",
    "Describe the app: where it is reached, its functions and views, rules, members, "
    "versions, latest changes and latest errors.",
)
def overview(builder: Builder, login: str, app: str, *, group: str | None = None) -> dict[str, Any]:
    return builder.read_app_overview(login, app, group=group)


@_step(
    "the app",
    "Read what one change did to the live app's data files: each one's diff.",
)
def read_change(
    builder: Builder,
    login: str,
    app: str,
    commit: Annotated[str, Field(description="Its full commit, from the overview.")],
) -> dict[str, Any]:
    return builder.read_change(login, app, commit)


@_step(
    "the app",
    "Read one error of the live app whole: a call its code failed, with its traceback, a start, "
    "or a webhook's call given up.",
)
def read_error(
    builder: Builder,
    login: str,
    app: str,
    error: Annotated[str, Field(description="Its id, such as e-1a2b3c4d5e6f.")],
) -> dict[str, Any]:
    return builder.read_error(login, app, error)


@_step(
    "the app",
    "Make the draft live if every check passes, the tests too, which can take minutes. It runs "
    "migrate.py on the live data, ends the preview, and starts the draft again from the new "
    "version. It only changes the app on this Cliquet server.",
    sandbox=True,
)
def publish(
    builder: Builder,
    login: str,
    app: str,
    remark: Annotated[
        str, Field(min_length=1, max_length=200, description="One line for the app's history.")
    ],
) -> dict[str, Any]:
    return builder.publish_app(login, app, remark)


@_step(
    "the app",
    "Delete an app that was never published, with its draft. A published one is refused: "
    "delete_app deletes it, once the person asks.",
)
def delete(builder: Builder, login: str, app: str) -> dict[str, Any]:
    return builder.delete_draft_app(login, app)


# The draft's files


@_step(
    "the draft's files",
    "The draft's files with their sizes, and the live data files.",
)
def list_files(builder: Builder, login: str, app: str) -> dict[str, Any]:
    return builder.list_files(login, app)


@_step(
    "the draft's files",
    f"Read a file from line `offset`, counted from 1, to its end or `limit` lines, up to "
    f"{amount_text(MAX_QUERY_ANSWER)}. A published app's data file is read from the live app, "
    "any other file from the draft.",
)
def read_file(
    builder: Builder,
    login: str,
    app: str,
    path: DraftPath,
    offset: Annotated[int, Field(ge=1)] = 1,
    limit: Annotated[int | None, Field(ge=1)] = None,
) -> dict[str, Any]:
    return builder.read_file(login, app, path, offset, limit)


@_step(
    "the draft's files",
    "Create or replace a draft's file.",
)
def write_file(
    builder: Builder, login: str, app: str, path: DraftPath, content: str
) -> dict[str, Any]:
    return builder.write_file(login, app, path, content)


@_step(
    "the draft's files",
    "Replace the exact text `old` by `new` in a draft's file, or lines first_line to "
    "last_line, given with first_text and last_text, their whole text as read_file gave it.",
)
def edit_file(
    builder: Builder,
    login: str,
    app: str,
    path: str,
    old: str = "",
    # Defaults to None only to follow `old`: an edit without it is refused.
    new: Annotated[
        str | None, Field(description="Replaces `old` or the lines: empty removes them."), NEEDED
    ] = None,
    replace_all: bool = False,
    first_line: Annotated[int | None, Field(ge=1)] = None,
    last_line: Annotated[int | None, Field(ge=1)] = None,
    first_text: str | None = None,
    last_text: str | None = None,
    size: Annotated[int | None, Field(description="The file's size in bytes, as read.")] = None,
) -> dict[str, Any]:
    edit = Edit(path, old, new, replace_all, first_line, last_line, first_text, last_text, size)
    return builder.draft_files.edit_file(login, app, edit)


@_step(
    "the draft's files",
    "Remove a file from the draft.",
)
def delete_file(builder: Builder, login: str, app: str, path: str) -> dict[str, Any]:
    return builder.delete_file(login, app, path)


@_step(
    "the draft's files",
    "Put an earlier version's code in the draft, to try and publish.",
)
def restore(
    builder: Builder,
    login: str,
    app: str,
    version: Annotated[str, Field(description="A version or commit from the overview.")],
) -> dict[str, Any]:
    return builder.restore_version(login, app, version)


@_step(
    "the draft's files",
    "Throw away the changes that aren't published: the draft is the live version again.",
)
def discard(builder: Builder, login: str, app: str) -> dict[str, Any]:
    return builder.discard_draft(login, app)


# Its checks


@_step(
    "its checks",
    "Prepare the draft, check its definition, its data and its views, and say what publishing "
    "changes, with warnings that don't block it. It runs no tests.",
    sandbox=True,
)
def check(builder: Builder, login: str, app: str) -> dict[str, Any]:
    return builder.check_app(login, app)


@_step(
    "its checks",
    "Run the draft's tests and return their output.",
    sandbox=True,
)
def test(
    builder: Builder,
    login: str,
    app: str,
    only: Annotated[str | None, Field(description="A pytest -k expression.")] = None,
) -> dict[str, Any]:
    return builder.run_tests(login, app, only)


# Its preview


@_step(
    "its preview",
    "Take screenshots of each of the draft's views on the preview, at two widths.",
    sandbox=True,
)
def screenshot(
    builder: Builder,
    login: str,
    app: str,
    view: Annotated[str | None, Field(description="One view only.")] = None,
    role: Role = None,
    theme: Theme = "light",
) -> Any:
    return builder.take_screenshots(login, app, role, view, theme)


@_step(
    "its preview",
    "Click through a draft view, then make its actions again on the preview, which keeps what "
    "they change.",
    sandbox=True,
)
def click(
    builder: Builder,
    login: str,
    app: str,
    view: View,
    steps: Annotated[list[dict[str, Any]], Field(description=CLICKS)],
    role: Role = None,
    width: Annotated[int, Field(ge=320, le=1280, description="In pixels.")] = 768,
    theme: Theme = "light",
) -> Any:
    return builder.try_view(login, app, view, steps, role, width, theme)


@_step(
    "its preview",
    "Start the preview again, on a new copy of the current data: the first try starts one.",
    sandbox=True,
)
def restart_preview(builder: Builder, login: str, app: str) -> dict[str, Any]:
    return builder.start_preview(login, app)


@_step(
    "its preview",
    "Stop the preview, and throw its copy of the data away.",
)
def stop_preview(builder: Builder, login: str, app: str) -> dict[str, Any]:
    return builder.stop_preview(login, app)


# What a view may use


@_step(
    "what a view may use",
    "List Lucide's icons whose name or tags hold any of the words, those that hold the most "
    "first, for App(..., icon=...) or a view's data-icon.",
    on_app=False,
)
def find_icons(
    builder: Builder,
    login: str,
    app: str,
    text: Annotated[str, Field(description="One or more words, such as film, money or delete.")],
) -> str:
    return builder.find_icons(text)


@_step(
    "what a view may use",
    "List the classes a view may use whose name holds the text, with what each does. A view "
    "refuses any other.",
    on_app=False,
)
def find_classes(
    builder: Builder,
    login: str,
    app: str,
    text: Annotated[str, Field(description="Such as card, stats, badge or layout-.")] = "",
) -> str:
    return builder.find_classes(text)
