"""The manifest itself: an entry for each of the app's functions, and its kinds."""

import inspect
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cliquet import __version__
from cliquet.app import ActionSpec, App, InvariantSpec, QuerySpec, ViewSpec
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

from .keys import claimed_arguments, completed_arguments, effect_key
from .kinds import claimable_kinds, effect_kinds, inbox_kinds
from .loading import LoadedApp, load_app
from .names import KEPT, clean_title, keep_wording, label, name_problem, title_problem
from .parts import Place, name_of, repeated, roles_of
from .reads import shown_reads, top_definitions
from .schemas import arguments_of, file_argument_of, output_schema_of, refuse_files, signature_of


def build_manifest(path: str | Path, module_name: str = "app") -> dict[str, Any]:
    """Load an app and return its manifest, or raise `AppError` listing every problem."""
    return manifest_of(load_app(path, module_name))


def manifest_of(loaded: LoadedApp) -> dict[str, Any]:
    """The manifest of a loaded app. Raises `AppError` with every problem found."""
    app, name = loaded.app, loaded.path.name
    file = Place(name)
    problems = file.problems
    script = _script(loaded.source, file)
    description = inspect.getdoc(loaded.module) or ""
    if not description:
        file.tell(
            "add a docstring at the top of app.py, after the `# /// script` block: one "
            "sentence saying what the app keeps. Agents see it first."
        )
    problems += check_clock(loaded.source, name)
    problems += check_markup(loaded.source, name)
    problems += check_randomness(loaded.source, name)
    problems += check_environment(loaded.source, name)
    problems += check_tests(loaded.path.parent, app.files)
    claimables = claimable_kinds(app, file)
    actions = [_action(app, spec, file) for spec in app.actions]
    claimables += effect_kinds(app, actions, file)
    inbox, inbox_claimables = inbox_kinds(app, actions, file)
    claimables += inbox_claimables
    queries = [_query(app, spec, file) for spec in app.queries]
    invariants = [_invariant(spec, file) for spec in app.invariants]
    views = [_view(app, spec, file) for spec in app.views]
    title = _app_title(app, problems)
    _check_names(app, file)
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


def _script(source: str, file: Place) -> dict[str, Any] | None:
    """The app's `# /// script` block, which pins the SDK, or None with a problem."""
    try:
        meta = read_script_metadata(source)
    except (ValueError, tomllib.TOMLDecodeError) as e:
        file.tell(f"the `# /// script` block can't be read: {e}")
        return None
    if meta is None:
        file.tell(
            "start the file with a PEP 723 block that pins the SDK: "
            f'`# /// script`, `# dependencies = ["{sdk_pin()}"]`, `# ///`'
        )
        return None
    if SDK_DISTRIBUTION not in required_names(meta):
        file.tell(f'add the SDK to the block\'s dependencies, such as "{sdk_pin()}"')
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


def _action(app: App, spec: ActionSpec, file: Place) -> dict[str, Any]:
    """An action's entry, with what it claims and completes, and an effect's key."""
    fn, place = spec.fn, file.function(spec.fn)
    sig = signature_of(fn, ActionContext, place)
    takes = arguments_of(fn, sig, place)
    file_argument = file_argument_of(takes.schema, place)
    output = None
    if sig:
        result = sig.return_annotation
        if result is sig.empty:
            place.tell("annotate what it returns: `-> None`, or a model such as `-> Imported`")
        elif result is not None:
            output = output_schema_of(fn, place)
            place.problems.extend(check_result(result, place.file))
    action = {
        "name": name_of(fn),
        "description": _description(fn, place),
        "roles": roles_of(app, spec.roles, place),
        "destructive": spec.destructive,
        "input_schema": takes.schema,
        "output_schema": output,
        # The argument that is a file the person uploads, by its name in the schema, or None.
        "file_argument": file_argument,
    }
    claimed = claimed_arguments(app, spec.claims, takes, place)
    # Only an action that claims something says so: an app that claims nothing keeps its
    # manifest.
    if claimed:
        action["claims"] = claimed
    completed = completed_arguments(app, spec.completes, takes, place)
    # Likewise, only an action that completes something says so.
    if completed:
        action["completes"] = completed
    # And only an effect says it is one, with its key: the argument whose value names it.
    if spec.effect is not None:
        action["effect"] = {"key": effect_key(spec.effect, takes, place)}
    return action


def _query(app: App, spec: QuerySpec, file: Place) -> dict[str, Any]:
    """A query's entry."""
    fn, place = spec.fn, file.function(spec.fn)
    sig = signature_of(fn, QueryContext, place)
    schema = arguments_of(fn, sig, place).schema
    refuse_files(schema, place)
    output = None
    if sig:
        result = sig.return_annotation
        if result is sig.empty or result is None:
            place.tell("annotate what it returns, such as `-> list[MonthTotal]`")
        else:
            output = output_schema_of(fn, place)
            place.problems.extend(check_result(result, place.file))
    return {
        "name": name_of(fn),
        "description": _description(fn, place),
        "roles": roles_of(app, spec.roles, place),
        "input_schema": schema,
        "output_schema": output,
    }


def _invariant(spec: InvariantSpec, file: Place) -> dict[str, Any]:
    """An invariant's entry: its rule, in one line."""
    place = file.function(spec.fn)
    sig = signature_of(spec.fn, InvariantContext, place)
    if sig:
        if len(sig.parameters) != 1:
            place.tell("an invariant takes only `ctx: InvariantContext`")
        if sig.return_annotation != list[str]:
            place.tell("annotate `-> list[str]`: the problems found, empty when the data is valid")
    if not spec.description.strip():
        place.tell('describe the rule in one line: @app.invariant("...")')
    return {"name": name_of(spec.fn), "description": spec.description}


def _view(app: App, spec: ViewSpec, file: Place) -> dict[str, Any]:
    """A view's entry. Its layout isn't here: it depends on the data and its arguments."""
    fn, place = spec.fn, file.function(spec.fn)
    sig = signature_of(fn, QueryContext, place)
    schema = arguments_of(fn, sig, place).schema
    refuse_files(schema, place)
    if sig:
        if sig.return_annotation is not Screen:
            place.tell("annotate `-> Screen`: the screen it lays out, from cliquet")
        for p in list(sig.parameters.values())[1:]:
            if p.default is p.empty:
                place.tell(
                    f"give `{p.name}` a default: a view opens from the app's tabs with no "
                    "arguments, such as `month: Month | None = None`"
                )
    if spec.title is not None:
        problem = title_problem(spec.title)
        if problem is not None:
            place.tell(problem)
    return {
        "name": name_of(fn),
        # The wording of its tab, or None: the tab then reads as the name.
        "title": clean_title(spec.title) if isinstance(spec.title, str) else None,
        "description": _description(fn, place),
        "roles": roles_of(app, spec.roles, place),
        "input_schema": schema,
    }


def _description(fn: Callable[..., Any], place: Place) -> str:
    """A function's docstring, or nothing, with a problem."""
    doc = inspect.getdoc(fn)
    if not doc:
        place.tell("add a docstring: it is the tool's description for agents")
        return ""
    return doc


def _check_names(app: App, file: Place) -> None:
    """Refuse a function's name that some MCP clients refuse, one given twice or kept for
    Cliquet, and an invariant's rule said twice."""
    tools = [name_of(s.fn) for s in [*app.actions, *app.queries, *app.views]]
    # What is left of a full name for a view's tool, after the app's: an action and a query
    # are functions a program calls, not tools.
    room = MAX_FULL_NAME - len(full_name(app.name, ""))
    for spec in [*app.actions, *app.queries, *app.views]:
        name, place = name_of(spec.fn), file.function(spec.fn)
        keep = ""
        if isinstance(spec, ViewSpec):
            # The tab's wording until now: the name, as a page shows it.
            keep = keep_wording(label(name), view=True)
        problem = name_problem(name, "the function", keep)
        if problem is not None:
            place.tell(problem)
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
            place.tell(
                f"the name is too long. Some MCP clients accept a tool's full name only up to "
                f"{MAX_FULL_NAME} characters, and {full} is {len(full)}. {shorten} to at most "
                f"{room} characters."
            )
    for name in repeated(tools):
        file.tell(f"two actions, queries or views are named {name!r}. Rename one.")
    for name in sorted(filter(reserved, set(tools))):
        file.tell(f"{name!r} starts with {PREFIX}, {KEPT}. Rename the function.")
    for description in repeated([rule.description for rule in app.invariants]):
        file.tell(f"two invariants are described as {description!r}. Make each description unique.")
