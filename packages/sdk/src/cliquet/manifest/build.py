"""The manifest itself: an entry for each of the app's functions, and its kinds."""

import inspect
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cliquet import __version__
from cliquet.app import ActionSpec, App, ViewSpec
from cliquet.checks import (
    check_clock,
    check_environment,
    check_markup,
    check_randomness,
    check_result,
    check_tests,
)
from cliquet.context import ActionContext, InvariantContext, QueryContext
from cliquet.errors import AppError, Problem
from cliquet.pep723 import SDK_DISTRIBUTION, read_script_metadata, required_names, sdk_pin
from cliquet.screens import Screen
from cliquet.tools import MAX_FULL_NAME, PREFIX, full_name, reserved

from .kinds import (
    claimable_kinds,
    claimed_arguments,
    completed_arguments,
    effect_key,
    effect_kinds,
    inbox_kinds,
)
from .loading import LoadedApp, load_app
from .names import KEPT, clean_title, keep_wording, label, name_problem, title_problem
from .parts import name_of, repeated, roles_of, where_is
from .reads import shown_reads, top_definitions
from .schemas import file_argument_of, input_schema_of, output_schema_of, refuse_files, signature_of


def build_manifest(path: str | Path, module_name: str = "app") -> dict[str, Any]:
    """Load an app and return its manifest, or raise `AppError` listing every problem."""
    return manifest_of(load_app(path, module_name))


def manifest_of(loaded: LoadedApp) -> dict[str, Any]:
    """The manifest of a loaded app. Raises `AppError` with every problem found."""
    app, file = loaded.app, loaded.path.name
    problems: list[Problem] = []
    script = _script(loaded.source, file, problems)
    description = inspect.getdoc(loaded.module) or ""
    if not description:
        message = (
            "add a docstring at the top of app.py, after the `# /// script` block: one "
            "sentence saying what the app keeps. Agents see it first."
        )
        problems.append(Problem(file, message))
    problems += check_clock(loaded.source, file)
    problems += check_markup(loaded.source, file)
    problems += check_randomness(loaded.source, file)
    problems += check_environment(loaded.source, file)
    problems += check_tests(loaded.path.parent, app.files)
    claimables = claimable_kinds(app, file, problems)
    actions = [_action(app, spec, file, problems) for spec in app.actions]
    claimables += effect_kinds(app, actions, file, problems)
    inbox, inbox_claimables = inbox_kinds(app, actions, file, problems)
    claimables += inbox_claimables
    queries = [_query(app, spec.fn, spec.roles, file, problems) for spec in app.queries]
    invariants = [_invariant(spec.fn, spec.description, file, problems) for spec in app.invariants]
    views = [_view(app, spec.fn, spec.roles, file, problems, spec.title) for spec in app.views]
    title = _app_title(app, problems)
    _check_names(app, file, problems)
    if problems:
        # A model several tools use has the same problem in each: it is said once.
        raise AppError(list(dict.fromkeys(problems)))
    manifest = {
        "sdk_version": __version__,
        "name": app.name,
        "title": title,
        "description": description,
        "files": list(app.files),
        "roles": list(app.roles),
        "accent": app.accent,
        "icon": app.icon,
        "timezone": app.timezone,
        "language": app.language,
        "script": script,
        "actions": actions,
        "invariants": invariants,
        "queries": queries,
        "views": views,
    }
    # Only an app that declares a kind of item has an inbox: an app with none keeps its manifest.
    if inbox:
        manifest["inbox"] = inbox
    # Likewise, only an app that declares a kind, or an effect, or an inbox, has them.
    if claimables:
        manifest["claimables"] = claimables
        # Its queries and views list what they read of `SHOWN`, which only such an app builds:
        # a manifest without it, written before they did, has them all built.
        manifest["reads_listed"] = True
        definitions = top_definitions(loaded.source)
        for spec, entry in zip([*app.queries, *app.views], [*queries, *views], strict=True):
            reads = shown_reads(name_of(spec.fn), definitions)
            if reads:
                entry["reads"] = reads
    return manifest


def _script(source: str, file: str, problems: list[Problem]) -> dict[str, Any] | None:
    try:
        meta = read_script_metadata(source)
    except (ValueError, tomllib.TOMLDecodeError) as e:
        problems.append(Problem(file, f"the `# /// script` block can't be read: {e}"))
        return None
    if meta is None:
        message = (
            "start the file with a PEP 723 block that pins the SDK: "
            f'`# /// script`, `# dependencies = ["{sdk_pin()}"]`, `# ///`'
        )
        problems.append(Problem(file, message))
        return None
    if SDK_DISTRIBUTION not in required_names(meta):
        message = f'add the SDK to the block\'s dependencies, such as "{sdk_pin()}"'
        problems.append(Problem(file, message))
    return meta


def _app_title(app: App, problems: list[Problem]) -> str | None:
    """The app's name as people read it, or None when it chose none: its pages then read its
    name."""
    if app.title is None:
        return None
    problem = title_problem(app.title, "the app's name as people read it")
    if problem is not None:
        problems.append(Problem(f"App({app.name!r})", problem))
        return None
    return clean_title(app.title)


def _action(app: App, spec: ActionSpec, file: str, problems: list[Problem]) -> dict[str, Any]:
    fn = spec.fn
    where = where_is(fn, file)
    sig = signature_of(fn, ActionContext, where, problems)
    schema, names = input_schema_of(fn, sig, where, file, problems)
    file_argument = file_argument_of(schema, where, problems)
    output = None
    if sig:
        result = sig.return_annotation
        if result is sig.empty:
            message = "annotate what it returns: `-> None`, or a model such as `-> Imported`"
            problems.append(Problem(where, message))
        elif result is not None:
            output = output_schema_of(fn, where, file, problems)
            problems += check_result(result, file)
    action = {
        "name": name_of(fn),
        "description": _description(fn, where, problems),
        "roles": roles_of(app, spec.roles, where, problems),
        "destructive": spec.destructive,
        "input_schema": schema,
        "output_schema": output,
        # The argument that is a file the person uploads, by its name in the schema, or None.
        "file_argument": file_argument,
    }
    claimed = claimed_arguments(app, spec.claims, schema, names, where, problems)
    # Only an action that claims something says so: an app that claims nothing keeps its
    # manifest.
    if claimed:
        action["claims"] = claimed
    completed = completed_arguments(app, spec.completes, schema, names, where, problems)
    # Likewise, only an action that completes something says so.
    if completed:
        action["completes"] = completed
    # And only an effect says it is one, with its key: the argument whose value names it.
    if spec.effect is not None:
        action["effect"] = {"key": effect_key(spec.effect, schema, names, where, problems)}
    return action


def _query(
    app: App,
    fn: Callable[..., Any],
    roles: tuple[str, ...] | None,
    file: str,
    problems: list[Problem],
) -> dict[str, Any]:
    where = where_is(fn, file)
    sig = signature_of(fn, QueryContext, where, problems)
    schema, _ = input_schema_of(fn, sig, where, file, problems)
    refuse_files(schema, where, problems)
    output = None
    if sig:
        result = sig.return_annotation
        if result is sig.empty or result is None:
            message = "annotate what it returns, such as `-> list[MonthTotal]`"
            problems.append(Problem(where, message))
        else:
            output = output_schema_of(fn, where, file, problems)
            problems += check_result(result, file)
    return {
        "name": name_of(fn),
        "description": _description(fn, where, problems),
        "roles": roles_of(app, roles, where, problems),
        "input_schema": schema,
        "output_schema": output,
    }


def _invariant(
    fn: Callable[..., Any], description: str, file: str, problems: list[Problem]
) -> dict[str, Any]:
    where = where_is(fn, file)
    sig = signature_of(fn, InvariantContext, where, problems)
    if sig:
        if len(sig.parameters) != 1:
            problems.append(Problem(where, "an invariant takes only `ctx: InvariantContext`"))
        if sig.return_annotation != list[str]:
            message = "annotate `-> list[str]`: the problems found, empty when the data is valid"
            problems.append(Problem(where, message))
    if not description.strip():
        problems.append(Problem(where, 'describe the rule in one line: @app.invariant("...")'))
    return {"name": name_of(fn), "description": description}


def _view(
    app: App,
    fn: Callable[..., Any],
    roles: tuple[str, ...] | None,
    file: str,
    problems: list[Problem],
    title: str | None,
) -> dict[str, Any]:
    """A view's entry. Its layout isn't here: it depends on the data and its arguments."""
    where = where_is(fn, file)
    sig = signature_of(fn, QueryContext, where, problems)
    schema, _ = input_schema_of(fn, sig, where, file, problems)
    refuse_files(schema, where, problems)
    if sig:
        if sig.return_annotation is not Screen:
            message = "annotate `-> Screen`: the screen it lays out, from cliquet"
            problems.append(Problem(where, message))
        for p in list(sig.parameters.values())[1:]:
            if p.default is p.empty:
                message = (
                    f"give `{p.name}` a default: a view opens from the app's tabs with no "
                    "arguments, such as `month: Month | None = None`"
                )
                problems.append(Problem(where, message))
    if title is not None:
        problem = title_problem(title)
        if problem is not None:
            problems.append(Problem(where, problem))
    return {
        "name": name_of(fn),
        # The wording of its tab, or None: the tab then reads as the name.
        "title": clean_title(title) if isinstance(title, str) else None,
        "description": _description(fn, where, problems),
        "roles": roles_of(app, roles, where, problems),
        "input_schema": schema,
    }


def _description(fn: Callable[..., Any], where: str, problems: list[Problem]) -> str:
    doc = inspect.getdoc(fn)
    if not doc:
        problems.append(Problem(where, "add a docstring: it is the tool's description for agents"))
        return ""
    return doc


def _check_names(app: App, file: str, problems: list[Problem]) -> None:
    tools = [name_of(s.fn) for s in [*app.actions, *app.queries, *app.views]]
    # What is left of a full name for a view's tool, after the app's: an action and a query
    # are functions a program calls, not tools.
    room = MAX_FULL_NAME - len(full_name(app.name, ""))
    for spec in [*app.actions, *app.queries, *app.views]:
        name, where = name_of(spec.fn), where_is(spec.fn, file)
        keep = ""
        if isinstance(spec, ViewSpec):
            # The tab's wording until now: the name, as a page shows it.
            keep = keep_wording(label(name), view=True)
        problem = name_problem(name, "the function", keep)
        if problem is not None:
            problems.append(Problem(where, problem))
        if isinstance(spec, ViewSpec) and len(name) > room:
            full = full_name(app.name, name)
            # The app's name already leaves room for Cliquet's own tools: shorten the longer one.
            if len(app.name) > len(name):
                shorten = (
                    f"Shorten the app's name, the longer of the two, to at most "
                    f"{len(app.name) - (len(full) - MAX_FULL_NAME)} characters, or the function's"
                )
            else:
                shorten = "Shorten the function's name"
            message = (
                f"the name is too long. Some MCP clients accept a tool's full name only up to "
                f"{MAX_FULL_NAME} characters, and {full} is {len(full)}. {shorten} to at most "
                f"{room} characters."
            )
            problems.append(Problem(where, message))
    for name in repeated(tools):
        message = f"two actions, queries or views are named {name!r}. Rename one."
        problems.append(Problem(file, message))
    for name in sorted(filter(reserved, set(tools))):
        message = f"{name!r} starts with {PREFIX}, {KEPT}. Rename the function."
        problems.append(Problem(file, message))
    for description in repeated([rule.description for rule in app.invariants]):
        message = f"two invariants are described as {description!r}. Make each description unique."
        problems.append(Problem(file, message))
