"""The worker: runs one app's code on the files it is given.

It is the SDK's engine. `Runtime` keeps the app's history in git and hands the code to
it; the server's engine does the same work in a sandbox. A worker never checks roles.
"""

import annotationlib
import base64
import importlib.util
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Collection, Generator, Iterable, Mapping, Sequence
from contextlib import chdir, contextmanager, suppress
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any, Protocol, TextIO
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError
from pydantic.fields import FieldInfo

from cliquet.claim_rules import key_arguments
from cliquet.context import (
    SHOWN,
    ActionContext,
    Caller,
    Claim,
    EffectItem,
    InvariantContext,
    NeedsYou,
    NeedsYouItem,
    QueryContext,
    reads_of,
)
from cliquet.errors import AppError, AppFailed, Denied, Problem, Refused, described, shortened
from cliquet.files import INPUTS, MIGRATION, declares, input_name
from cliquet.inputs import Input
from cliquet.limits import MAX_RESULT, size_text
from cliquet.logs import answers_apart, log_to_stderr
from cliquet.manifest import arguments_model, load_app, manifest_of, return_adapter
from cliquet.screens import finish, lay_out
from cliquet.store import write_files
from cliquet.tools import CHECK, PUBLISH, listed, wrong_arguments

# App functions run with their folder as the current directory, which is shared by the
# whole process. One lock keeps two calls from changing it at the same time.
_APP_CODE = threading.RLock()


class InvalidArguments(ValueError):
    """The call can't be made as it was asked, such as with arguments that don't match the
    action's or the query's schema."""


class WrongArguments(InvalidArguments):
    """The arguments don't fit the tool's schema: one it doesn't take, one missing, or a value
    of the wrong type."""


@dataclass(frozen=True)
class Refusal:
    """The change was refused, by the action itself (`message`) or by invariants."""

    message: str | None = None
    invariants: dict[str, list[str]] = field(default_factory=dict)
    descriptions: dict[str, str] = field(default_factory=dict)

    def __str__(self) -> str:
        lines = [self.message] if self.message else []
        for name, problems in self.invariants.items():
            lines.append(f"Refused by: {self.descriptions.get(name, name)}")
            lines += [f"  - {p}" for p in problems]
        return "\n".join(lines)


@dataclass(frozen=True)
class Committed:
    """The change was committed. `commit` is None when it changed nothing.

    `result` is what the action returned, as JSON data: None for `-> None`. It isn't
    stored, so a call `replayed` by its request id has no result. A committed transaction
    lists in `commits` every commit it kept, oldest first, one per call, and `commit` is
    the last; for anything else `commits` is empty. `relied` holds the claims the call relied
    on, each with the keys the call named that it holds, and `unheld` the keys it named that
    nobody held. `completed` holds the keys its commit completes.

    In an app with effects, `asked` holds the effects its commit asked for, each `{"key",
    "effect", "arguments"}`, `answered` the keys of those it was answered without running,
    asked already, and `freed` the keys an undo freed, each with the commit that asked for
    it. `effects` is what a change kept on
    HEAD, or a committed transaction, answers of its effects, as `Effects.answer`
    gives each: None in an app without effects.
    """

    commit: str | None
    files: list[str]
    result: Any = None
    replayed: bool = False
    commits: list[str] = field(default_factory=list)
    relied: dict[str, list[str]] = field(default_factory=dict)
    unheld: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    asked: list[dict[str, Any]] = field(default_factory=list)
    answered: list[str] = field(default_factory=list)
    freed: dict[str, str] = field(default_factory=dict)
    effects: list[dict[str, Any]] | None = None


type Outcome = Committed | Refusal


@dataclass(frozen=True)
class Changes:
    """The files a change touched: each file's new content, or None if it was removed.

    `result` is what the action returned, as JSON data: None for `-> None`, and for any
    change that isn't an action's. `keyed` holds, for an action whose arguments make keys, those
    it claims or completes and an effect's key, the value each of them has once validated, by
    its name in the schema, when it is text: the value its keys are made of, which may differ
    from the one the call sent. None for any other.
    """

    files: dict[str, bytes | None]
    result: Any = None
    keyed: dict[str, str] | None = None


@dataclass(frozen=True)
class Checked:
    """What a check of the data found: the invariants' refusal, and the views' problems."""

    refusal: Refusal | None
    views: list[Problem]


class Engine(Protocol):
    """What runs an app's code. `Runtime` works on any engine.

    Every engine reports a failure of the app's code as `AppFailed`; `Refused` and `Denied`
    keep the app's own message. An invariant that raises, or returns something other than a
    list of messages, is such a failure: nothing is committed.
    """

    manifest: dict[str, Any]

    def run_action(
        self,
        caller: Caller,
        now: datetime,
        action: str,
        arguments: dict[str, Any],
        files: dict[str, bytes],
        inputs: Mapping[str, Input] | None = None,
    ) -> Changes | Refusal:
        """Run an action on a working copy of `files`, then every invariant. `inputs` holds
        the file of its file argument, if it takes one and the call gave it."""
        ...

    def apply(
        self,
        caller: Caller,
        label: str,
        files: dict[str, bytes],
        result: dict[str, bytes],
    ) -> Changes | Refusal:
        """Check a change made elsewhere: `files` before, `result` after."""
        ...

    def query_json(
        self,
        caller: Caller,
        now: datetime,
        query: str,
        arguments: dict[str, Any],
        files: dict[str, bytes],
        state: str | None,
        claims: Mapping[str, Claim] | None = None,
        needs_you: NeedsYou | None = None,
        effects: Sequence[EffectItem] | None = None,
        unbuilt: Collection[str] = (),
    ) -> Any:
        """Run a query read-only, and return its result as JSON data. `claims` are the live
        claims it sees as `ctx.claims`, `needs_you` what it sees as `ctx.needs_you`, and
        `effects` what it sees as `ctx.effects`. Reading one of those `unbuilt` names, which
        Cliquet didn't build for it, raises `NotRead`."""
        ...

    def view(
        self,
        caller: Caller,
        now: datetime,
        view: str,
        arguments: dict[str, Any],
        files: dict[str, bytes],
        state: str | None,
        claims: Mapping[str, Claim] | None = None,
        needs_you: NeedsYou | None = None,
        effects: Sequence[EffectItem] | None = None,
        unbuilt: Collection[str] = (),
    ) -> dict[str, Any]:
        """Lay out a view read-only, and return `{"arguments", "body"}`: the arguments that draw
        it again, and its tree, which the runtime checks. `claims`, `needs_you`, `effects` and
        `unbuilt` are as a query's."""
        ...

    def check(self, now: datetime, files: dict[str, bytes]) -> Checked:
        """Run every invariant on `files`, and lay out every view for each of its roles."""
        ...


class Worker:
    """The engine that runs an app's code in this process."""

    def __init__(self, app_py: str | Path, module_name: str = "app") -> None:
        loaded = load_app(app_py, module_name)
        self.manifest = manifest_of(loaded)
        self.app_file = loaded.path
        app = loaded.app
        # Every caller's ctx.now is in the app's own zone, whatever the clock's.
        self._zone: tzinfo = UTC if app.timezone == "UTC" else ZoneInfo(app.timezone)
        self._files = tuple(self.manifest["files"])
        self._views = {m["name"]: m for m in self.manifest["views"]}
        actions = self.manifest["actions"]
        self._no_result = {m["name"] for m in actions if m["output_schema"] is None}
        self._file_arguments = {m["name"]: m.get("file_argument") for m in actions}
        # The arguments of each action whose values make keys, by their names in its schema.
        self._keyed = {m["name"]: key_arguments(m) for m in actions}
        self._descriptions = {m["name"]: m["description"] for m in self.manifest["invariants"]}
        # The names of the app's actions, queries and views, by their list in the manifest.
        self.names = {
            kind: frozenset(m["name"] for m in self.manifest[kind])
            for kind in ("actions", "queries", "views")
        }
        self._functions: dict[str, Callable[..., Any]] = {
            getattr(s.fn, "__name__", ""): s.fn for s in [*app.actions, *app.queries, *app.views]
        }
        self._invariants = [(getattr(s.fn, "__name__", ""), s.fn) for s in app.invariants]
        self._models: dict[str, type[BaseModel]] = {}
        self._snapshot_lock = threading.Lock()
        self._kept: tuple[str | None, tempfile.TemporaryDirectory[str]] | None = None

    def _local(self, now: datetime) -> datetime:
        """The clock's instant in the app's own zone, as ctx.now gives it."""
        return now.astimezone(self._zone)

    def _context(
        self,
        caller: Caller,
        now: datetime,
        claims: Mapping[str, Claim] | None,
        needs_you: NeedsYou | None,
        effects: Sequence[EffectItem] | None,
        unbuilt: Collection[str],
        function: str,
    ) -> QueryContext:
        """A query's or a view's `ctx`, its times in the app's own zone, for `function`, such
        as `query rooms`, which reading one of the `unbuilt` names fails."""
        shown = {
            key: replace(one, until=self._local(one.until)) for key, one in (claims or {}).items()
        }
        listed = needs_you if needs_you is not None else NeedsYou()
        needed = NeedsYou(
            (replace(one, since=self._local(one.since)) for one in listed),
            listed.more,
            listed.not_kept,
        )
        seen = tuple(
            replace(
                one,
                asked=self._local(one.asked),
                since=self._local(one.since),
                until=None if one.until is None else self._local(one.until),
            )
            for one in effects or ()
        )
        return QueryContext(
            caller, self._local(now), shown, needed, seen, frozenset(unbuilt), function
        )

    def close(self) -> None:
        """Remove the kept snapshot of the data."""
        with self._snapshot_lock:
            if self._kept is not None:
                _remove(self._kept[1])
                self._kept = None

    # The actions

    def run_action(
        self,
        caller: Caller,
        now: datetime,
        action: str,
        arguments: dict[str, Any],
        files: dict[str, bytes],
        inputs: Mapping[str, Input] | None = None,
    ) -> Changes | Refusal:
        """Run an action on a working copy of `files`, then every invariant.

        The file of its file argument, in `inputs`, is in the working copy's `INPUTS` folder,
        read-only, while the action runs, and the argument is its path: it is gone before the
        invariants run. Raises `WrongArguments` for a file the call should bring and didn't,
        or one for an argument that isn't a file, and `AppError` when what it returns doesn't
        match its return annotation, or its JSON is longer than `MAX_RESULT`. Its changes give
        the validated values of the arguments its keys are made of (`Changes.keyed`).
        """
        fn = self._functions[action]
        given = self._given(action, arguments, inputs or {})
        paths = {argument: f"{INPUTS}/{one.name}" for argument, one in given.items()}
        parsed = self._parsed(action, fn, ActionContext, {**arguments, **paths})
        kwargs = {name: getattr(parsed, name) for name in type(parsed).model_fields}
        ctx = ActionContext(caller, self._local(now))

        def run() -> Any:
            with _inputs(given), _app_code():
                value = fn(ctx, **kwargs)
            if action in self._no_result:
                return None  # `-> None`: whatever it returns is ignored, as before results
            return result_json(fn, value, f"action {action}", bounded=True)

        changes = self._execute(caller, action, files, run)
        names = self._keyed[action]
        if isinstance(changes, Refusal) or not names:
            return changes
        return replace(changes, keyed=_keyed(parsed, names))

    def _given(
        self, action: str, arguments: dict[str, Any], inputs: Mapping[str, Input]
    ) -> dict[str, Input]:
        """The file each of the action's file arguments gets, with its name in `INPUTS`."""
        argument = self._file_arguments.get(action)
        wrong = [name for name in inputs if name != argument]
        if wrong:
            raise WrongArguments(f"{listed(wrong)} isn't a file the action {action} takes.")
        if argument is not None and arguments.get(argument) is not None and not inputs:
            raise WrongArguments(
                f"{argument} is a file the person uploads, and the call brought none: pass "
                "the reference ask_for_file gives."
            )
        return {name: Input(input_name(one.name), one.content) for name, one in inputs.items()}

    def edit(
        self, caller: Caller, label: str, files: dict[str, bytes], edit: Callable[[], None]
    ) -> Changes | Refusal:
        """Run an edit made outside any action, then every invariant. It has no result."""

        def run() -> None:
            edit()  # whatever the edit returns is dropped

        return self._execute(caller, label, files, run)

    def apply(
        self, caller: Caller, label: str, files: dict[str, bytes], result: dict[str, bytes]
    ) -> Changes | Refusal:
        """Check a change made elsewhere: `files` before, `result` after."""

        def put() -> None:
            for name in files:
                if name not in result:
                    Path(name).unlink()
            write_files(Path("."), result)

        return self._execute(caller, label, files, put)

    # The reads

    def query_json(
        self,
        caller: Caller,
        now: datetime,
        query: str,
        arguments: dict[str, Any],
        files: dict[str, bytes],
        state: str | None,
        claims: Mapping[str, Claim] | None = None,
        needs_you: NeedsYou | None = None,
        effects: Sequence[EffectItem] | None = None,
        unbuilt: Collection[str] = (),
    ) -> Any:
        """Run a query read-only, and return its result as JSON data, as its output schema
        describes it. It sees `claims` as `ctx.claims`, `needs_you` as `ctx.needs_you`, and
        `effects` as `ctx.effects`, and reading one of the `unbuilt` raises `NotRead`.

        Raises `AppError` when what it returns doesn't match its return annotation.
        """
        fn = self._functions[query]
        kwargs = self._validate(query, fn, QueryContext, arguments)
        ctx = self._context(caller, now, claims, needs_you, effects, unbuilt, f"query {query}")
        with _APP_CODE, self._snapshot(files, state) as snapshot, chdir(snapshot), _app_code():
            result = fn(ctx, **kwargs)
        return result_json(fn, result, f"query {query}", bounded=False)

    def view(
        self,
        caller: Caller,
        now: datetime,
        view: str,
        arguments: dict[str, Any],
        files: dict[str, bytes],
        state: str | None,
        claims: Mapping[str, Claim] | None = None,
        needs_you: NeedsYou | None = None,
        effects: Sequence[EffectItem] | None = None,
        unbuilt: Collection[str] = (),
    ) -> dict[str, Any]:
        """Lay out a view read-only, and return `{"arguments", "body"}`: the arguments that draw
        it again, and its tree, which the runtime checks. It sees `claims` as `ctx.claims`,
        `needs_you` as `ctx.needs_you`, and `effects` as `ctx.effects`, and reading one of the
        `unbuilt` raises `NotRead`.

        Raises `WrongArguments` for arguments the view doesn't take, and `AppError` for a
        screen that can't be laid out, such as a template that uses a value it isn't given.
        """
        fn = self._functions[view]
        kwargs = self._validate(view, fn, QueryContext, arguments)
        ctx = self._context(caller, now, claims, needs_you, effects, unbuilt, f"view {view}")
        with _APP_CODE, self._snapshot(files, state) as snapshot, chdir(snapshot):
            with _app_code():
                screen = fn(ctx, **kwargs)
            # The template may read the values' properties, which are the app's code too.
            try:
                return lay_out(screen, view, self._model(view, fn))
            except AppError, Refused, Denied:
                raise
            except Exception as e:
                raise AppFailed.of(e, " while laying out the screen") from e

    def check(self, now: datetime, files: dict[str, bytes]) -> Checked:
        """Run every invariant on `files`, and lay out every view for each of its roles, as
        anyone else and as the app's owner, so a screen that shows the owner more is checked
        both ways. A problem both ways is told once, and one only the owner's is marked so.

        Raises `AppFailed` if an invariant fails."""
        with _workspace(files) as data, _read_only(data):
            refusal = self._run_invariants(Caller("cliquet", None), data, data, CHECK)
        views: list[Problem] = []
        for name, spec in self._views.items():
            for role in spec["roles"] or [None]:
                who = f"view {name}" + (f", as {role}" if role else "")
                anyone = self._view_problems(name, spec, role, False, now, files)
                owner = self._view_problems(name, spec, role, True, now, files)
                views += [Problem(who, message) for message in anyone]
                views += [Problem(f"{who} (the owner)", m) for m in owner if m not in anyone]
        return Checked(refusal, views)

    def _view_problems(
        self,
        name: str,
        spec: dict[str, Any],
        role: str | None,
        owner: bool,
        now: datetime,
        files: dict[str, bytes],
    ) -> list[str]:
        """What is wrong with the view `name` laid out on `files` for `role`, as the owner or
        not."""
        try:
            # Built as a request builds it, so a read the scan missed fails here.
            unbuilt = set(SHOWN) - set(reads_of(self.manifest, spec))
            caller = Caller("cliquet", role, owner=owner)
            raw = self.view(caller, now, name, {}, files, None, unbuilt=unbuilt)
            finish(raw, self.manifest, role, name)
        except AppError as e:
            return [p.message for p in e.problems]
        except Exception as e:
            return [f"it failed while laying out its screen: {described(e)[1]}"]
        return []

    # The write path

    def _execute(
        self, caller: Caller, label: str, files: dict[str, bytes], run: Callable[[], Any]
    ) -> Changes | Refusal:
        """Run `run` on a working copy, then every invariant. What it returns is the result."""
        with _workspace(files) as before, _workspace(files) as work:
            with _read_only(before):
                with _APP_CODE, chdir(work):
                    try:
                        answered = run()
                    except Refused as e:
                        return Refusal(message=e.message)
                names = _names(work)
                extra = [name for name in names if not declares(self._files, name)]
                if extra:
                    return Refusal(
                        message=f"the change left files the app doesn't declare: "
                        f"{', '.join(extra)}. App(files=[...]) declares "
                        f"{listed(list(self._files))}: declare them there too, or remove them."
                    )
                with _read_only(work):
                    refusal = self._run_invariants(caller, before, work, label)
            if refusal is not None:
                return refusal
            # Every file left is declared: any other refused the change.
            result = {n: (work / n).read_bytes() for n in names if (work / n).is_file()}
        return Changes(
            {f: result.get(f) for f in sorted({*files, *result}) if files.get(f) != result.get(f)},
            answered,
        )

    def _run_invariants(
        self, caller: Caller, before: Path, after: Path, label: str
    ) -> Refusal | None:
        """Run every invariant: the refusal of those that found problems, if any.

        Raises `AppFailed` if one raises, or returns something other than a list of messages.
        """
        ctx = InvariantContext(caller, before, label)
        problems: dict[str, list[str]] = {}
        for name, fn in self._invariants:
            with _APP_CODE, chdir(after):
                try:
                    found = fn(ctx)
                except Exception as e:  # Refused too: an invariant answers its problems
                    raise AppFailed.of(e, f", in the invariant {name}") from e
            if not isinstance(found, list) or not all(isinstance(p, str) for p in found):
                shown = shortened(repr(found), 200)
                raise AppFailed(
                    f"TypeError: the invariant {name} returned {shown}, not a list of messages",
                    "TypeError",
                )
            if found:
                problems[name] = found
        if not problems:
            return None
        return Refusal(invariants=problems, descriptions=self._descriptions)

    def _model(
        self, name: str, fn: Callable[..., Any], context: type = QueryContext
    ) -> type[BaseModel]:
        """The model of a function's arguments, made once."""
        model = self._models.get(name)
        if model is None:
            model = self._models[name] = arguments_model(fn, context)
        return model

    def _validate(
        self, name: str, fn: Callable[..., Any], context: type, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        parsed = self._parsed(name, fn, context, arguments)
        return {field: getattr(parsed, field) for field in type(parsed).model_fields}

    def _parsed(
        self, name: str, fn: Callable[..., Any], context: type, arguments: dict[str, Any]
    ) -> BaseModel:
        """A function's arguments, validated. Raises `WrongArguments` saying what is wrong."""
        model = self._model(name, fn, context)
        try:
            # A key a record doesn't have is refused, at any depth, rather than dropped: an
            # agent's misspelt key would otherwise lose what it held, with no word said.
            return model.model_validate(arguments, extra="forbid")
        except ValidationError as e:
            takes = {_public(key, f): f.description for key, f in model.model_fields.items()}
            problems = wrong_arguments(name, e.errors(include_url=False), takes, arguments)
            raise WrongArguments(problems) from e

    @contextmanager
    def _snapshot(self, files: dict[str, bytes], state: str | None) -> Generator[Path]:
        """A read-only folder holding `files`, kept per `state` when it names one: until a
        read of another state, so whoever takes one holds `_APP_CODE` until it is done."""
        if state is None:
            with _workspace(files) as root, _read_only(root):
                yield root
            return
        with self._snapshot_lock:
            if self._kept is None or self._kept[0] != state:
                if self._kept is not None:
                    _remove(self._kept[1])
                directory = tempfile.TemporaryDirectory(prefix="cliquet-data-")
                write_files(Path(directory.name), files)
                _freeze(Path(directory.name))
                self._kept = (state, directory)
            root = Path(self._kept[1].name)
        yield root


def _keyed(parsed: BaseModel, names: Collection[str]) -> dict[str, str]:
    """The validated value of each argument in `names`, by its public name, as JSON, so an
    enum gives its value. One that isn't text makes no key, and isn't given."""
    values = {}
    for name, info in type(parsed).model_fields.items():
        public = _public(name, info)
        if public in names:
            value = parsed.model_dump(mode="json", include={name})[name]
            if isinstance(value, str):
                values[public] = value
    return values


def _public(name: str, field: FieldInfo) -> str:
    """An argument's public name: the one a call gives it, as its schema lists it."""
    alias = field.validation_alias
    return alias if isinstance(alias, str) else field.alias or name


def _return_text(fn: Callable[..., Any]) -> str:
    """The return annotation as the app's code writes it."""
    return annotationlib.get_annotations(fn, format=annotationlib.Format.STRING)["return"]


def result_json(fn: Callable[..., Any], value: Any, where: str, *, bounded: bool) -> Any:
    """What an action or a query returned, as JSON data by alias, as its `output_schema`
    describes it. `where` names it, such as "query stock".

    Raises `AppError` if it doesn't match its return annotation, or, when `bounded`, if
    its JSON is longer than `MAX_RESULT`.
    """
    name = getattr(fn, "__name__", repr(fn))
    try:
        raw = return_adapter(fn).dump_json(value, by_alias=True, warnings="error")
    except ValueError:  # pydantic's serialization errors are ValueErrors
        shown = shortened(repr(value), 200)
        message = f"{name} returned {shown}, which doesn't match `-> {_return_text(fn)}`"
        raise AppError([Problem(where, message)]) from None
    if bounded and len(raw) > MAX_RESULT:
        message = (
            f"{name} returned a result of more than {size_text(MAX_RESULT)} as JSON. Return less."
        )
        raise AppError([Problem(where, message)])
    return json.loads(raw)


def json_length(data: Any) -> int:
    """How many bytes `data` takes as compact UTF-8 JSON: what `MAX_RESULT` bounds."""
    return len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())


def undo_files(
    current: dict[str, bytes], before: dict[str, bytes], after: dict[str, bytes], commit: str
) -> dict[str, bytes]:
    """The data with what `commit` changed undone, keeping later changes. Raises `Refused`."""
    result = dict(current)
    short = commit[:7]
    for name in sorted({*before, *after}):
        old, new = before.get(name), after.get(name)
        if old == new:
            continue
        now = result.get(name)
        if now == old:
            continue
        if now == new:
            if old is None:
                del result[name]
            else:
                result[name] = old
            continue
        if now is None or old is None or new is None:
            raise Refused(f"{short} can't be undone: {name} was added or removed, then changed")
        result[name] = _merge(now, new, old, name, short)
    return result


@contextmanager
def _inputs(given: Mapping[str, Input]) -> Generator[None]:
    """The files of a call in its working copy, the current folder, in `INPUTS`, read-only:
    removed when the block ends, before anything looks at what the call left."""
    if not given:
        yield
        return
    folder = Path(INPUTS)
    folder.mkdir()
    for one in given.values():
        (folder / one.name).write_bytes(one.content)
    _freeze(folder)
    try:
        yield
    finally:
        # The app's code may have changed what is there: whatever is left is removed.
        with suppress(OSError):
            _thaw(folder)
        shutil.rmtree(folder, ignore_errors=True)


@contextmanager
def _app_code() -> Generator[None]:
    """Report what the app's code raises as `AppFailed`, with it as the cause. `Refused` and
    `Denied` keep the app's own message."""
    try:
        yield
    except Refused, Denied:
        raise
    except Exception as e:
        raise AppFailed.of(e) from e


def _names(root: Path) -> list[str]:
    """The name of every file under `root`, relative to it, sorted."""
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if not p.is_dir())


def _freeze(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        path.chmod(0o555 if path.is_dir() else 0o444)


def _thaw(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)


def _remove(directory: tempfile.TemporaryDirectory[str]) -> None:
    _thaw(Path(directory.name))
    directory.cleanup()


@contextmanager
def _workspace(files: dict[str, bytes]) -> Generator[Path]:
    directory = tempfile.TemporaryDirectory(prefix="cliquet-work-")
    try:
        root = Path(directory.name)
        write_files(root, files)
        yield root
    finally:
        _remove(directory)


@contextmanager
def _read_only(root: Path) -> Generator[None]:
    _freeze(root)
    try:
        yield
    finally:
        _thaw(root)


def _merge(current: bytes, base: bytes, target: bytes, name: str, short: str) -> bytes:
    """Three-way merge: apply base -> target onto current, as `git merge-file` does."""
    with tempfile.TemporaryDirectory(prefix="cliquet-merge-") as tmp:
        paths = []
        for label, content in (("current", current), ("base", base), ("target", target)):
            p = os.path.join(tmp, label)
            Path(p).write_bytes(content)
            paths.append(p)
        result = subprocess.run(["git", "merge-file", "-p", *paths], capture_output=True)
    if result.returncode != 0:
        raise Refused(f"{short} can't be undone: {name} changed since in the same places")
    return result.stdout


# The worker process: a Worker behind a pipe, one JSON object per line.

# The ops that name a function of the app: what it is, and its list in the manifest. The
# server's engine names what it asked for by it too.
NAMED_OPS = {
    "call": ("action", "actions"),
    "query": ("query", "queries"),
    "view": ("view", "views"),
}
_MIGRATE_ERROR = "migrate.py must define migrate()"


class _UnknownOp(Exception):
    def __init__(self, op: object) -> None:
        self.op = op


class _MissingMigration(Exception):
    pass


# How much of a traceback a failed call's answer carries: its end, where the app's code is.
MAX_TRACEBACK = 8_000


def handle(worker: Worker, folder: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Run one request and return its answer, without the `id`."""
    op = request.get("op") if isinstance(request, dict) else None
    if not isinstance(op, str):
        return error_json("unknown", "the request names no op")
    named = NAMED_OPS.get(op)
    if named is not None:
        noun, kind = named
        name = request.get("name")
        if not isinstance(name, str) or name not in worker.names[kind]:
            return error_json("unknown", f"there is no {noun} named {name}")
    try:
        return _answer(worker, folder, request)
    except InvalidArguments as e:
        return error_json("invalid_arguments", str(e))
    except Refused as e:
        return error_json("refused", e.message)
    except Denied as e:
        return error_json("denied", str(e))
    except _MissingMigration:
        return error_json("failed", _MIGRATE_ERROR)
    except AppFailed as e:
        return _failed(str(e), e.kind, e.__cause__)
    except AppError as e:
        return _app_error(e, folder)
    except _UnknownOp as e:
        return error_json("unknown", f"unknown op {e.op}")
    except Exception as e:
        return _failed(f"{type(e).__name__}: {e}", type(e).__name__, e)


def _allow_cpu(seconds: int) -> None:
    """Let this process use `seconds` more of CPU, from now: past them, the system stops it.

    A soft limit, which the process sets on itself: whoever started it needs no right over it.
    """
    try:
        import resource

        _, hard = resource.getrlimit(resource.RLIMIT_CPU)
        soft = math.ceil(time.process_time()) + seconds
        if hard != resource.RLIM_INFINITY:
            soft = min(soft, hard)
        resource.setrlimit(resource.RLIMIT_CPU, (soft, hard))
    except ImportError, OSError, ValueError:
        pass


def serve(folder: Path, lines: Iterable[str], out: TextIO, cpu_seconds: int | None = None) -> None:
    """Load the app in `folder`, then answer each request line on `out`. With `cpu_seconds`,
    each request may use that much CPU."""
    try:
        worker = Worker(folder / "app.py")
    except AppError as e:
        _write(out, {"id": None, **_app_error(e, folder)})
        return
    try:
        for line in lines:
            if not line.strip():
                continue
            if cpu_seconds is not None:
                _allow_cpu(cpu_seconds)
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                _write(out, {"id": None, **error_json("failed", "not JSON")})
                continue
            answer = handle(worker, folder, request)
            _write(out, {"id": request.get("id") if isinstance(request, dict) else None, **answer})
    finally:
        worker.close()


def main(argv: list[str] | None = None) -> int:
    """`python -m cliquet.worker <folder> [cpu seconds]`: answer on the pipe, everything else
    on stderr. With the seconds, each request may use that much CPU."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) not in (1, 2) or (len(args) == 2 and not args[1].isdigit()):
        print("usage: python -m cliquet.worker <folder> [cpu seconds]", file=sys.stderr)
        return 2
    cpu_seconds = int(args[1]) if len(args) == 2 else None
    with answers_apart() as out:
        log_to_stderr(("cliquet",))
        serve(Path(args[0]), sys.stdin, out, cpu_seconds)
    return 0


def _answer(worker: Worker, folder: Path, request: dict[str, Any]) -> dict[str, Any]:
    op = request["op"]  # a string: `handle` checked it
    if op == "manifest":
        return {"result": worker.manifest}
    if op == "call":
        result = worker.run_action(
            _caller(request),
            _now(request),
            request["name"],
            request["arguments"],
            _decode(request["files"]),
            _inputs_of(request.get("inputs")),
        )
        return _change(result)
    if op == "apply":
        result = worker.apply(
            _caller(request),
            request["label"],
            _decode(request["files"]),
            _decode(request["result"]),
        )
        return _change(result)
    if op == "migrate":
        # The publish keeps the migration's change, so the invariants check it as the publish.
        result = worker.edit(
            _caller(request), PUBLISH, _decode(request["files"]), _migration(folder)
        )
        return _change(result)
    if op == "query":
        result = worker.query_json(
            _caller(request),
            _now(request),
            request["name"],
            request["arguments"],
            _decode(request["files"]),
            request.get("state"),
            claims_of(request.get("claims")),
            needs_you_of(request.get("needs_you")),
            effects_of(request.get("effects")),
            _unbuilt(request),
        )
        return {"result": result}
    if op == "view":
        screen = worker.view(
            _caller(request),
            _now(request),
            request["name"],
            request["arguments"],
            _decode(request["files"]),
            request.get("state"),
            claims_of(request.get("claims")),
            needs_you_of(request.get("needs_you")),
            effects_of(request.get("effects")),
            _unbuilt(request),
        )
        return {"result": screen}
    if op == "check":
        checked = worker.check(_now(request), _decode(request["files"]))
        refusal = None if checked.refusal is None else _refusal(checked.refusal)
        views = [{"where": p.where, "message": p.message} for p in checked.views]
        return {"result": {"refusal": refusal, "views": views}}
    raise _UnknownOp(op)


def _caller(request: dict[str, Any]) -> Caller:
    """The caller a request names, from the fields this version knows: an app's worker runs
    the SDK its lock pins, which a newer server may send more to."""
    data = request["caller"]
    return Caller(**{one.name: data[one.name] for one in fields(Caller) if one.name in data})


def _now(request: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(request["now"])


def claims_of(sent: Sequence[Mapping[str, Any]] | None) -> dict[str, Claim]:
    """The live claims a query or a view sees, from what a request to the worker carries: none
    for None, as for an app that declares no kind of claim."""
    return {
        one["key"]: Claim(
            one["key"],
            one["by"],
            one.get("token_name"),
            datetime.fromisoformat(one["until"]),
            bool(one["mine"]),
        )
        for one in sent or []
    }


def _unbuilt(request: dict[str, Any]) -> frozenset[str]:
    """What Cliquet didn't build for a query or a view, as the request names it: nothing when
    it names nothing, as from a server that builds everything."""
    return frozenset(request.get("unbuilt") or ())


def claims_json(claims: Mapping[str, Claim] | None) -> list[dict[str, Any]]:
    """The live claims as a request to the worker carries them, each time as ISO text."""
    return [
        {
            "key": one.key,
            "by": one.by,
            "token_name": one.token_name,
            "until": one.until.isoformat(),
            "mine": one.mine,
        }
        for one in (claims or {}).values()
    ]


def needs_you_of(sent: Mapping[str, Any] | None) -> NeedsYou:
    """What needs the caller, from what `cliquet.needs_you` answers, as a request to the worker
    carries it too: nothing for None, as for an app whose actions complete nothing."""
    sent = sent or {}
    return NeedsYou(
        (
            NeedsYouItem(
                one["source"],
                one["key"],
                tuple(one["roles"]),
                datetime.fromisoformat(one["since"]),
                one["what"],
            )
            for one in sent.get("items") or []
        ),
        int(sent.get("more", 0)),
        int(sent.get("not_kept", 0)),
    )


def needs_you_json(needs_you: NeedsYou | None) -> dict[str, Any] | None:
    """What needs the caller as a request to the worker carries it, each time as ISO text:
    None when there is nothing to say, so the request carries nothing."""
    if needs_you is None or not (needs_you or needs_you.more or needs_you.not_kept):
        return None
    return {
        "items": [
            {
                "source": one.source,
                "key": one.key,
                "roles": list(one.roles),
                "since": one.since.isoformat(),
                "what": one.what,
            }
            for one in needs_you
        ],
        "more": needs_you.more,
        "not_kept": needs_you.not_kept,
    }


def effects_of(sent: Sequence[Mapping[str, Any]] | None) -> tuple[EffectItem, ...]:
    """The effects the caller may see, from what `Runtime.effects_for_view` gives, as a request
    to the worker carries them too: none for None, as for an app with no effect."""
    return tuple(
        EffectItem(
            one["effect"],
            one["key"],
            dict(one["arguments"]),
            one["status"],
            datetime.fromisoformat(one["asked"]),
            datetime.fromisoformat(one["since"]),
            None if one.get("until") is None else datetime.fromisoformat(one["until"]),
            one.get("result"),
            one.get("reason"),
        )
        for one in sent or []
    )


def effects_json(effects: Sequence[EffectItem] | None) -> list[dict[str, Any]] | None:
    """The effects the caller may see as a request to the worker carries them, each time as
    ISO text: None when there are none, so the request carries nothing."""
    if not effects:
        return None
    return [
        {
            "effect": one.effect,
            "key": one.key,
            "arguments": dict(one.arguments),
            "status": one.status,
            "asked": one.asked.isoformat(),
            "since": one.since.isoformat(),
            "until": None if one.until is None else one.until.isoformat(),
            "result": one.result,
            "reason": one.reason,
        }
        for one in effects
    ]


def _decode(files: dict[str, str]) -> dict[str, bytes]:
    return {name: base64.b64decode(text) for name, text in files.items()}


def _inputs_of(inputs: dict[str, dict[str, str]] | None) -> dict[str, Input]:
    """The files of a call, as the request carries them: each argument's name and base64."""
    return {
        argument: Input(str(one["name"]), base64.b64decode(one["content"]))
        for argument, one in (inputs or {}).items()
    }


def _encode(changes: dict[str, bytes | None]) -> dict[str, str | None]:
    return {
        name: None if content is None else base64.b64encode(content).decode()
        for name, content in changes.items()
    }


def _change(result: Changes | Refusal) -> dict[str, Any]:
    if isinstance(result, Refusal):
        return {"refusal": _refusal(result)}
    answer = {"changes": _encode(result.files), "result": result.result}
    if result.keyed is not None:
        answer["keyed"] = result.keyed
    return answer


def _refusal(refusal: Refusal) -> dict[str, Any]:
    return {
        "message": refusal.message,
        "invariants": refusal.invariants,
        "descriptions": refusal.descriptions,
    }


def _migration(folder: Path) -> Callable[[], None]:
    path = folder / MIGRATION
    if not path.is_file():
        raise _MissingMigration
    spec = importlib.util.spec_from_file_location("cliquet_migration", path)
    if spec is None or spec.loader is None:
        raise _MissingMigration
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    migrate = getattr(module, "migrate", None)
    if not callable(migrate):
        raise _MissingMigration
    return migrate


def error_json(kind: str, message: str) -> dict[str, Any]:
    """The answer of a call that failed: `kind` says how, `message` what to tell the caller."""
    return {"error": {"kind": kind, "message": message}}


def _failed(
    message: str, exception: str | None, raised: BaseException | None = None
) -> dict[str, Any]:
    """The answer of a call the app's code failed: `type` is the exception's, as Cliquet read
    it from the exception, so the server never takes it from the text. With what the code
    `raised`, `traceback` is the end of its traceback, which says where in app.py: the
    server keeps it for the app's owner."""
    error = {"kind": "failed", "message": message, "type": exception}
    if raised is not None:
        error["traceback"] = "".join(traceback.format_exception(raised))[-MAX_TRACEBACK:]
    return {"error": error}


def _app_error(error: AppError, folder: Path) -> dict[str, Any]:
    """An app's problems, each with where it is in the app's folder, so the builder and the
    engine name the line, and as one text."""
    inside = f"{folder.resolve()}/"
    answer = error_json("app_error", "\n".join(f"- {p.message}" for p in error.problems))
    answer["error"]["problems"] = [
        {"where": p.where.removeprefix(inside), "message": p.message} for p in error.problems
    ]
    return answer


def _write(out: TextIO, answer: dict[str, Any]) -> None:
    out.write(json.dumps(answer, separators=(",", ":")) + "\n")
    out.flush()


if __name__ == "__main__":
    sys.exit(main())
