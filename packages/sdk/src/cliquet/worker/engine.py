"""The engine: one app, loaded in this process, whose code runs on the files it is given."""

import annotationlib
import json
import tempfile
import threading
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import chdir, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ValidationError
from pydantic.fields import FieldInfo

from cliquet.arguments import wrong_arguments
from cliquet.claim_rules import key_arguments
from cliquet.context import (
    SHOWN,
    ActionContext,
    Caller,
    Claim,
    EffectItem,
    InvariantContext,
    NeedsYou,
    QueryContext,
    reads_of,
)
from cliquet.errors import AppError, AppFailed, Denied, Problem, Refused, described
from cliquet.files import INPUTS, declares, input_name
from cliquet.inputs import Input
from cliquet.limits import MAX_RESULT, size_text
from cliquet.manifest import arguments_model, load_app, manifest_of, return_adapter
from cliquet.outcomes import Changes, Checked, Refusal, WrongArguments
from cliquet.screens import finish, lay_out
from cliquet.store import write_files
from cliquet.tools import CHECK
from cliquet.words import listed, shortened

from .folders import freeze, inputs_folder, names_in, read_only, remove, workspace

# App functions run with their folder as the current directory, which is shared by the
# whole process. One lock keeps two calls from changing it at the same time.
_APP_CODE = threading.RLock()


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
                remove(self._kept[1])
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
            with inputs_folder(given), _app_code():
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
        with workspace(files) as data, read_only(data):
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
        with workspace(files) as before, workspace(files) as work:
            with read_only(before):
                with _APP_CODE, chdir(work):
                    try:
                        answered = run()
                    except Refused as e:
                        return Refusal(message=e.message)
                names = names_in(work)
                extra = [name for name in names if not declares(self._files, name)]
                if extra:
                    return Refusal(
                        message=f"the change left files the app doesn't declare: "
                        f"{', '.join(extra)}. App(files=[...]) declares "
                        f"{listed(list(self._files))}: declare them there too, or remove them."
                    )
                with read_only(work):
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
            with workspace(files) as root, read_only(root):
                yield root
            return
        with self._snapshot_lock:
            if self._kept is None or self._kept[0] != state:
                if self._kept is not None:
                    remove(self._kept[1])
                directory = tempfile.TemporaryDirectory(prefix="cliquet-data-")
                write_files(Path(directory.name), files)
                freeze(Path(directory.name))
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
