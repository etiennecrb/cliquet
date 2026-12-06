"""A builder's program, as `build_app` runs it: the draft's files written first, then a Python
program over `builder`, the builder's steps, `app`, the draft's own functions on its preview,
and `cliquet`, the draft's built-ins there.

The program runs once, in the owner's sandbox, and is never run again: it isn't one change, so
what its calls wrote stays when it fails. Each call of `builder.<step>(...)` does what the
step's tool does, with its own deadline for the starts it waits for, and each step that runs in
the sandbox counts as a run. A step that can't do what was asked raises `ValueError` in the
program, saying what to call next. Each call of `app.<name>(...)` or `cliquet.<name>(...)`
runs on the preview as the program's role, which the first one starts, and keeps what it
changes there at once.
"""

import ast
import json
import re
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, TypeAliasType, Union, get_args, get_origin

from cliquet.errors import AppError, AppFailed, shortened
from cliquet.execution import (
    CANT,
    WRONG_ARGUMENTS,
    Answer,
    Call,
    Failed,
    Interpreter,
    Limits,
    Lost,
    Namespace,
    Program,
    Raised,
    Returned,
    keyword_only,
    not_named,
    signatures,
)
from cliquet.limits import MAX_QUERY_ANSWER, amount_text, size_text
from cliquet.programs import printed_block
from cliquet.tools import APP, CLIQUET, listed
from cliquet.worker import json_length
from cliquet_server.apps import AppStarting, SandboxStarting
from cliquet_server.executor import Picture, SandboxError, no_screenshots, png_height
from cliquet_server.limiter import Limits as PersonLimits
from cliquet_server.sandbox_time import OverBudget

from .core import Builder
from .errors import BuilderError, no_such_app
from .files import Edit
from .steps import STEPS, WrongArguments, admit, admit_try
from .trying import ViewTried, cut_note, in_theme, is_screen, picture_name

NAME: Final = "builder"
"""The name a program reaches the builder's steps by."""
_CLASS = "_Builder"

LIMITS: Final = Limits(seconds=30.0, memory=256 << 20, calls=2_000)
"""What a builder's program may use: its own running time, not the time its steps take."""

# What a step answers in a program, when not what its tool's run gives.
_RETURNS = {"screenshot": "list[str]", "click": "dict[str, Any]"}
# A view's decorator, at the start of a line of app.py: `@shop.view(...)`.
_VIEW = re.compile(rb"^[ \t]*@\w+\.view\b", re.MULTILINE)
# The builder's steps after which a program is told that no screenshot can be taken: those
# that look at the views, or check or publish them.
_SEES = frozenset({"check", "publish", "screenshot", "click"})
# The most JSON of a call's result that click answers a program, and the most characters of
# the answer of a call it made again on the preview: a view's screen is its picture.
MAX_CLICKED_RESULT: Final = 2_000


def stubs() -> str:
    """The stubs a builder's program is type-checked against: `_Builder`, with one method per
    step, then `builder`."""
    lines = ["from typing import Any, Literal", "", f"class {_CLASS}:"]
    for step in STEPS.values():
        parameters = [
            f"{name}: {_type_text(one.annotation)}{'' if one.is_required() else ' = ...'}"
            for name, one in step.arguments.model_fields.items()
        ]
        # By position or by name, then by name only: the interpreter names those given by
        # position from these.
        given = ", ".join(["self", *keyword_only(parameters, step.by_position())])
        answer = _RETURNS.get(step.name) or _type_text(step.run.__annotations__["return"])
        lines.append(f"    def {step.name}({given}) -> {answer}:")
        lines.append(f"        {json.dumps(step.does)}")
    lines += ["", f"{NAME}: {_CLASS}", ""]
    return "\n".join(lines)


def functions_text() -> str:
    """The builder's functions, by what they work on, as a tool's description lists them."""
    parts: dict[str, list[str]] = {}
    for step in STEPS.values():
        # In their order, the optional ones as one `...`, and those by name only as `name=...`.
        shown: list[str] = []
        for index, (name, one) in enumerate(step.arguments.model_fields.items()):
            if not one.is_required():
                shown += [] if shown[-1:] == ["..."] else ["..."]
            else:
                shown.append(name if index < step.by_position() else f"{name}=...")
        parts.setdefault(step.part, []).append(f"{step.name}({', '.join(shown)})")
    return "; ".join(f"{part}: {', '.join(names)}" for part, names in parts.items())


def _type_text(kind: Any) -> str:
    """A type as stubs write it, such as `int | None` or `Literal["light", "dark"]`."""
    if isinstance(kind, TypeAliasType):
        return _type_text(kind.__value__)
    if kind is None or kind is type(None):
        return "None"
    if kind is Any:
        return "Any"
    origin, args = get_origin(kind), get_args(kind)
    if origin is Literal:
        return f"Literal[{', '.join(json.dumps(one) for one in args)}]"
    if origin is Union:
        return " | ".join(_type_text(one) for one in args)
    if origin is not None:
        return f"{origin.__name__}[{', '.join(_type_text(one) for one in args)}]"
    return kind.__name__


@dataclass
class Built:
    """What a builder's program did: its value, or why it stopped, its calls, what to say of
    the draft and its preview, and the pictures its steps took."""

    value: Any = None
    # Why the program stopped, when it didn't run to its end: None when it did.
    stopped: str | None = None
    # False when it never started, as when the owner's sandbox is still starting.
    ran: bool = True
    calls: list[Call] = field(default_factory=list)
    # The call that stopped it, by its place in `calls`.
    raised: int | None = None
    notices: list[str] = field(default_factory=list)
    # The files build_app wrote or edited before the program ran.
    written: list[str] = field(default_factory=list)
    # Each picture with the line that names it.
    pictures: list[tuple[str, bytes]] = field(default_factory=list)
    # What the program printed, also when it stopped.
    printed: str = ""

    def note(self, notice: str | None) -> None:
        """Say `notice` once in the answer, after the value."""
        if notice and notice not in self.notices:
            self.notices.append(notice)


class _DraftFailed(Exception):
    """The draft's code failed in the program's call at `index` of its calls: the program
    stops, and the message says why."""

    def __init__(self, index: int, text: str) -> None:
        super().__init__(text)
        self.index = index


class BuildRun:
    """One run of a builder's program, for the owner `login`'s app `app`, its draft's
    functions called as `role`: answers each of its calls."""

    def __init__(
        self,
        builder: Builder,
        limits: PersonLimits | None,
        login: str,
        app: str,
        role: str | None,
        built: Built,
    ) -> None:
        self.builder, self.apps, self.limits = builder, builder.apps, limits
        self.login, self.app, self.role = login, app, role
        self.built = built

    def run(self, interpreter: Interpreter, code: str) -> None:
        """Run the program once, in the owner's sandbox, and keep how it ended in `built`."""
        namespaces = (Namespace(NAME, stubs()), Namespace(APP, None), Namespace(CLIQUET, None))
        program = Program(code, namespaces, LIMITS)
        built = self.built
        try:
            # The sandbox up first, within the call's deadline: one still starting is told so.
            with self.apps.sandbox(self.login):
                pass
            ended = interpreter.run(self.login, program, self.answer)
        except _DraftFailed as failed:
            call = built.calls[failed.index]
            built.raised = failed.index
            built.stopped = (
                f"The program stopped at line {call.line}: the draft's code failed in "
                f"{call.namespace}.{call.function}: {failed}"
            )
            return
        except SandboxStarting:
            built.ran = False
            built.stopped = (
                "Your sandbox is still starting, which can take a few minutes after a deploy, so "
                "the program didn't run. Send it again in a minute."
            )
            return
        except (SandboxError, OverBudget) as error:
            done = "stopped" if built.calls else "can't run"
            built.stopped = f"The program {done} in your sandbox: {error}"
            return
        except Lost:
            built.stopped = (
                "The sandbox lost the program while it waited, as when it restarts, and it isn't "
                f"run again. What its calls did stays: {NAME}.overview() and "
                f"{NAME}.list_files() show where the app is."
            )
            return
        built.printed = ended.printed
        if isinstance(ended, Failed):
            built.stopped = _stopped(ended)
            if ended.call is not None:
                built.raised = _index(built.calls, ended.call)
            return
        built.value = ended.value

    def answer(self, call: Call) -> Answer:
        """Answer one of the program's calls: a step's, or one of the draft's functions."""
        self.built.calls.append(call)
        if call.namespace in (APP, CLIQUET):
            return self._app(call)
        return self._step(call)

    def _step(self, call: Call) -> Answer:
        """Run a step as its tool runs it, with its own deadline for the starts it waits for."""
        step = STEPS.get(call.function)
        if step is None:
            return Raised(
                WRONG_ARGUMENTS,
                f"{NAME} has no function {call.function}. Its functions are {listed(list(STEPS))}.",
            )
        if call.positional:
            # The interpreter names them from the stubs: one that didn't sent them unnamed.
            known = signatures((Namespace(NAME, stubs()),))
            return Raised(WRONG_ARGUMENTS, not_named(call, known))
        try:
            given = step.given(call.arguments)
        except WrongArguments as error:
            return Raised(WRONG_ARGUMENTS, str(error))
        app = self.app if step.on_app else ""
        try:
            with self.apps.builder_call():
                if step.sandbox:
                    admit(self.apps, self.limits, self.login, runs=True)
                result = step.run(self.builder, self.login, app, **given)
        except (BuilderError, OverBudget, SandboxStarting, AppStarting) as error:
            return _cant(f"{NAME}.{step.name}", error)
        value = self._shown(step.name, given, result)
        if json_length(value) > MAX_QUERY_ANSWER:
            return Raised(
                CANT,
                f"What {NAME}.{step.name} answers is more than the "
                f"{amount_text(MAX_QUERY_ANSWER)} a call may answer in a program. Ask for less, "
                "or answer only what you need from it in another call.",
            )
        return Returned(value)

    def _app(self, call: Call) -> Answer:
        """Answer a call of one of the draft's functions, on its preview as the role."""
        try:
            with self.apps.builder_call():
                # A call that starts the preview is a run, as restart_preview is.
                admit_try(self.builder, self.limits, self.login, self.app)
                answer, notice = self.builder.trying.answer_call(
                    self.login, self.app, self.role, call
                )
        except (BuilderError, OverBudget, SandboxStarting, AppStarting) as error:
            return _cant(f"{call.namespace}.{call.function}", error)
        except (AppFailed, AppError) as error:
            # The draft's code failed: the program stops, and its owner reads why.
            raise _DraftFailed(len(self.built.calls) - 1, _failure(error)) from error
        self.built.note(notice)
        return answer

    def _shown(self, name: str, given: dict[str, Any], result: Any) -> Any:
        """What a step answers the program, its pictures kept for the answer: their names."""
        if name == "screenshot":
            pictures, notice = result
            self.built.note(notice)
            return [self._picture(picture, given) for picture in pictures]
        if name == "click":
            return self._clicked(given, result)
        return result

    def _picture(self, picture: Picture, given: dict[str, Any]) -> str:
        """Keep one of screenshot's pictures, and give its name."""
        role, theme = given["role"], given["theme"]
        name = self._named(picture_name(picture, theme))
        note = cut_note(picture.view, role, picture.width, theme, picture.height, picture.shown)
        self.built.pictures.append((_line(name, note), picture.png))
        return name

    def _clicked(self, given: dict[str, Any], tried: ViewTried) -> dict[str, Any]:
        """Keep click's picture, and give what the clicks did, with the picture's name."""
        view, role, width, theme = (given[key] for key in ("view", "role", "width", "theme"))
        self.built.note(tried.notice)
        steps = len(given["steps"])
        who = f"as {role}" if role else "as everyone"
        name = self._named(
            f"{view}, {who}, after {steps} steps, at {width} pixels{in_theme(theme)}"
        )
        shown = png_height(tried.png)
        note = cut_note(view, role, width, theme, tried.height, shown)
        self.built.pictures.append((_line(name, note), tried.png))
        calls = [clicked_call(call) for call in tried.calls]
        kept = [kept_call(call) for call in tried.kept]
        return {"picture": name, "calls": calls, "error": tried.error, "kept": kept}

    def _named(self, what: str) -> str:
        """A new picture's name, numbered in the program's order."""
        return f"Picture {len(self.built.pictures) + 1}: {what}"


def clicked_call(call: dict[str, Any]) -> dict[str, Any]:
    """One of a click's calls, as a program gets it: its tool, its arguments and its error,
    with an action's or a query's result when it is small. A view's screen is its picture."""
    shown = {key: call[key] for key in ("tool", "arguments", "error")}
    result = call["result"]
    if call["error"] is not None or is_screen(result):
        return shown
    if json_length(result) <= MAX_CLICKED_RESULT:
        return {**shown, "result": result}
    return {
        **shown,
        "cut": f"Its result is more than {MAX_CLICKED_RESULT:,} bytes of JSON, so it isn't "
        f"shown: read what you need with one of {APP}'s queries.",
    }


def kept_call(kept: dict[str, Any]) -> dict[str, Any]:
    """A click's call made again on the preview, its answer cut past `MAX_CLICKED_RESULT`."""
    text = kept["text"]
    if len(text) <= MAX_CLICKED_RESULT:
        return kept
    return {
        **kept,
        "text": shortened(text, MAX_CLICKED_RESULT),
        "cut": f"Its answer is more than {MAX_CLICKED_RESULT:,} characters, so only its start "
        f"is shown: read what you need with one of {APP}'s queries.",
    }


def build(
    builder: Builder,
    interpreter: Interpreter,
    limits: PersonLimits | None,
    login: str,
    app: str,
    code: str | None,
    files: Mapping[str, str] | None,
    edits: Sequence[Mapping[str, Any]],
    role: str | None,
) -> Built:
    """Write `files`, then make `edits`, all or nothing, then run `code` over the builder's
    steps and the draft's functions as `role`: what `build_app` does. A change that can't be
    made raises `BuilderError`, and then nothing is written and the program doesn't run."""
    if code is None and not files and not edits:
        raise BuilderError("Give code to run, or files or edits to write: build_app got none.")
    if (files or edits) and builder.apps.database.app(login, app) is None:
        raise BuilderError(
            f"You have no app named {app}, so nothing was written. Create it first with "
            f'build_app(app="{app}", code="{NAME}.create()"), then write its files.'
        )
    if code is not None:
        # The program runs in the sandbox: refused before anything is written, once the month's
        # sandbox time is used.
        admit(builder.apps, limits, login, runs=False)
    built = Built()
    if files or edits:
        changes = builder.change_files(
            login, app, files, [_edit(n, one) for n, one in enumerate(edits, 1)]
        )
        for change in changes:
            built.note(_written(change))
            if change["path"] not in built.written:
                built.written.append(change["path"])
    if code is not None:
        BuildRun(builder, limits, login, app, role, built).run(interpreter, code)
        if not built.calls:
            _note_did_nothing(builder, login, app, built)
        if any(call.namespace == NAME and call.function in _SEES for call in built.calls):
            _note_no_screenshots(builder, login, app, built)
    return built


def _note_no_screenshots(builder: Builder, login: str, app: str, built: Built) -> None:
    """Say that no screenshot nor click can be taken, for a draft with views on a server that
    knows its sandbox has no browser."""
    try:
        code = (builder.drafts.folder(login, app) / "app.py").read_bytes()
    except OSError:
        return
    said = no_screenshots(builder.apps.executor) if _VIEW.search(code) else None
    if said is not None:
        built.note(f"{said} Until then, you can't see the app's views: tell the person.")


def _note_did_nothing(builder: Builder, login: str, app: str, built: Built) -> None:
    """Say why a program that made no call may have done nothing: there is no such app, or
    its answer is a program quoted as a string, which never ran."""
    if builder.apps.database.app(login, app) is None:
        built.note(no_such_app(app))
    if built.stopped is None and isinstance(built.value, str) and _calls_ours(built.value):
        built.note(
            "Your program's answer is a string holding a program, which didn't run: send the "
            "code itself, not quoted."
        )


def _calls_ours(text: str) -> bool:
    """Whether `text` is Python that calls a function of `builder`, `app` or `cliquet`."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
    except SyntaxError, ValueError, RecursionError:
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            root = node.func
            while isinstance(root, ast.Attribute | ast.Call | ast.Subscript):
                root = root.func if isinstance(root, ast.Call) else root.value
            if isinstance(root, ast.Name) and root.id in (NAME, APP, CLIQUET):
                return True
    return False


def _cant(name: str, error: Exception) -> Raised:
    """What a call of `name` that can't be made raises, for `error`: a start still going on,
    or what the step answers."""
    if isinstance(error, SandboxStarting | AppStarting):
        which = "Your sandbox" if isinstance(error, SandboxStarting) else "The app"
        return Raised(
            CANT,
            f"{which} is still starting, which can take a few minutes after a deploy. Call "
            f"{name} again in a minute: the start goes on meanwhile.",
        )
    return Raised(CANT, str(error))


def _edit(number: int, given: Mapping[str, Any]) -> Edit:
    """One of `build_app`'s edits, checked as edit_file checks its arguments."""
    try:
        checked = STEPS["edit_file"].given(dict(given))
    except WrongArguments as error:
        raise BuilderError(f"Edit {number} was refused, so nothing was written: {error}") from None
    return Edit(**checked)


def _written(change: dict[str, Any]) -> str:
    """The line that says what one of the changes before the program wrote."""
    path, size = change["path"], f"{change['size']:,} bytes"
    if "replaced" in change:
        return f"Edited {path}: {change['replaced']} replaced, now {size}."
    if "removed" in change:
        return f"Edited {path}: {change['removed']} lines replaced, now {size}."
    return f"Wrote {path}: {size}."


def _failure(error: AppFailed | AppError) -> str:
    """What the draft's code failing says to its owner."""
    if isinstance(error, AppError):
        problems = "\n".join(f"- {problem.message}" for problem in error.problems)
        return f"what it answered doesn't fit:\n{problems}"
    return str(error)


def _stopped(failed: Failed) -> str:
    """Why a program stopped, where, and on what."""
    where = "" if failed.line is None else f" at line {failed.line}"
    source = f": {failed.source.strip()}" if failed.source else ""
    return f"The program stopped{where}{source}\n{failed.kind}: {failed.message}"


def _index(calls: list[Call], call: Call) -> int | None:
    """Where `call` is among the program's calls: the last one equal to it."""
    return next((n for n in reversed(range(len(calls))) if calls[n] == call), None)


def call_text(call: Call) -> str:
    """A call as a program writes it, its arguments shortened: `builder.check()`."""

    def shown(value: Any) -> str:
        return shortened(json.dumps(value, ensure_ascii=False), 80)

    given = ", ".join(
        [
            *(shown(value) for value in call.positional),
            *(f"{name}={shown(value)}" for name, value in call.arguments.items()),
        ]
    )
    return f"{call.namespace}.{call.function}({given})"


def answer_texts(built: Built) -> list[str]:
    """What a builder's program answers in text, each its own block: its value as JSON, or
    why it stopped, or that its value is too large, with its calls, then what it printed,
    then the notices, one a line."""
    if built.stopped is None and json_length(built.value) <= MAX_QUERY_ANSWER:
        parts = [json.dumps(built.value, indent=2, ensure_ascii=False)]
    else:
        why = built.stopped or (
            f"The program's answer is more than the {size_text(MAX_QUERY_ANSWER)} of JSON it may "
            "be, so it wasn't sent: return less, such as counts or the first few items."
        )
        parts = ["\n\n".join([why, _calls_text(built), _left_text(built)])]
    if built.printed:
        parts.append(printed_block(built.printed))
    if built.notices:
        parts.append("\n".join(built.notices))
    return parts


def _calls_text(built: Built) -> str:
    """The program's calls, in order, the one that raised marked."""
    if not built.calls:
        return "It made no call."
    lines = ["Its calls, in order:"]
    for number, call in enumerate(built.calls):
        raised = " <- this one raised" if number == built.raised else ""
        lines.append(f"{number + 1}. line {call.line}: {call_text(call)}{raised}")
    return "\n".join(lines)


def _left_text(built: Built) -> str:
    """What stays of a program that didn't answer, and what to send again."""
    said = []
    if built.written:
        said.append(
            f"build_app wrote {listed(built.written)} before the program ran: they are in the "
            "draft, so send the program again without those files and edits."
        )
    if built.calls:
        said.append(
            "What its calls wrote stays in the draft, and what they changed on the preview "
            "stays there: send only what is left to do."
        )
    if said:
        return " ".join(said)
    if not built.ran:
        return "Nothing was written: send the program again once your sandbox is ready."
    return "Nothing was written: fix the program, then send it again."


def _line(name: str, note: str) -> str:
    """The line before a picture: its name, then what to know of it, if anything."""
    return f"{name}. {note}" if note else name
