"""The builder's tools, thin over `Builder`, served on the person's endpoint to the people
who may build: `add_builder` adds them to a FastMCP server, and `BuildersOnly` keeps them to
those people."""

import inspect
import json
from collections.abc import Callable, Collection, Sequence
from functools import partial, wraps
from typing import Annotated, Any

import anyio
import mcp_types as mt
from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError, ToolError
from fastmcp.resources import Resource, ResourceResult
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from fastmcp.utilities.types import Image
from mcp_types import CallToolRequestParams, CallToolResult, TextContent
from pydantic import Field, WithJsonSchema

from cliquet import views
from cliquet.errors import described, report_unexpected, shortened
from cliquet.execution import Interpreter
from cliquet.screens import FORMAT
from cliquet.screenshot import Theme
from cliquet_server.apps import Apps, AppStarting, SandboxStarting
from cliquet_server.arguments import App, Arguments, Role
from cliquet_server.callers import caller, draws_screens, token_newcomer
from cliquet_server.db import Right, may
from cliquet_server.executor import Picture, png_height
from cliquet_server.limiter import Limits
from cliquet_server.programs import CallerSandbox
from cliquet_server.sandbox_time import OverBudget
from cliquet_server.settings import Settings
from cliquet_server.tooling import DESTROYS, READS, WRITES, answer, idempotent

from .core import Builder
from .docs import Topic
from .errors import BuilderError
from .panel import panel_html, panel_uri, panel_uris
from .programs import answer_texts, build, functions_text
from .steps import STEPS, Step, admit, admit_try
from .trying import ViewTried, cut_note, in_theme, picture_name

# Follows the person's endpoint's own instructions, for a person who may build.
INSTRUCTIONS = """\
The person may also build apps here, with build_app: one call writes a draft's files, then runs \
a program over the builder's functions, such as builder.check(), and the draft's own on its \
preview. Nothing is live until builder.publish(remark). Start with docs(). The draft's \
functions, builder.click, builder.screenshot and preview_app use the preview, which the first of \
them starts; read_app_data, write_app_data and show_app use the live app's data. When the person \
has data of their own, call ask_for_data_file; never retype it. Publish an app, delete one, or \
discard a draft only once the person agreed: before a publish, show them what builder.check() \
says it changes."""

# One of build_app's edits, as its tool lists it: edit_file's arguments, path and new first.
# Its call checks each one as edit_file does, in plain words.
EDIT = STEPS["edit_file"].schema()

# The view a tool shows: the first, as the app's page opens, when none is named.
FirstView = Annotated[str | None, Field(description="A view: the first if left out.")]

# What a person who may not build is told when they call one of the builder's tools.
NOT_A_BUILDER = "Building apps isn't open to you on this server: ask its operator."


# What each tool does, by `cliquet_server.tooling`'s hints. A tool that may remove what the
# person keeps, a draft's file, the live version or its data, is destructive. A preview is a
# throwaway copy, so what a tool changes or drops on one isn't. Building the draft writes its
# app.py.lock, so a tool that builds it writes. Reading a published app's draft may start it
# from the live code, which changes nothing the person sees, so a tool that does still reads.


def builder_enabled(settings: Settings) -> bool:
    """True when this server has a way to know who is building."""
    return settings.dev_login is not None or settings.auth == "oidc"


class BuildersOnly(Middleware):
    """Show and run the builder's tools, `tools`, and its panels only for a person who
    may build, as the database says at each request, and append the builder's instructions
    to the server's for them. Any other call of one is refused. A newcomer who will build
    once they have a login sees them too, and each refuses them until then.

    Each call of a builder's tool has one deadline for every start it waits for,
    `Apps.builder_wait` from when it begins: a call that waits for its sandbox, then for its
    app, still answers before an MCP client gives up on it. Each step it makes in the owner's
    sandbox is let in by `steps.admit`, as it starts.
    """

    def __init__(self, apps: Apps, tools: Collection[str], instructions: str) -> None:
        self.apps, self.tools, self.instructions = apps, frozenset(tools), instructions

    def _builds(self) -> bool:
        """Whether the person behind the request may build, or will once a newcomer chooses
        a login: never when there is nobody."""
        newcomer = token_newcomer()
        if newcomer is not None:
            return newcomer.builds
        try:
            # One who must verify their email still sees the tools, each refusing them.
            return may(caller(self.apps, listing=True), Right.BUILD)
        except ToolError:
            return False

    def _instructed(self, given: str | None) -> str | None:
        """The server's instructions, with the builder's after them for a builder."""
        if not self._builds():
            return given
        return f"{given}\n\n{self.instructions}" if given else self.instructions

    async def on_initialize(
        self,
        context: MiddlewareContext[mt.InitializeRequest],
        call_next: CallNext[mt.InitializeRequest, mt.InitializeResult | None],
    ) -> mt.InitializeResult | None:
        """The answer to a client that opens a session, as before 2026-07-28."""
        result = await call_next(context)
        if result is None:
            return None
        return result.model_copy(update={"instructions": self._instructed(result.instructions)})

    async def on_discover(
        self,
        context: MiddlewareContext[mt.DiscoverRequest],
        call_next: CallNext[mt.DiscoverRequest, mt.DiscoverResult | dict[str, Any]],
    ) -> mt.DiscoverResult | dict[str, Any]:
        """The answer to a client that asks what the server is, from 2026-07-28."""
        result = await call_next(context)
        if not isinstance(result, mt.DiscoverResult):
            return result
        return result.model_copy(update={"instructions": self._instructed(result.instructions)})

    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        """Every tool for a builder, and the others only for anyone else."""
        listed = await call_next(context)
        if self._builds():
            return listed
        return [tool for tool in listed if tool.name not in self.tools]

    async def on_list_resources(
        self,
        context: MiddlewareContext[mt.ListResourcesRequest],
        call_next: CallNext[mt.ListResourcesRequest, Sequence[Resource]],
    ) -> Sequence[Resource]:
        """Every resource for a builder, and all but the builder's panels for anyone else."""
        listed = await call_next(context)
        if self._builds():
            return listed
        return [resource for resource in listed if str(resource.uri) not in panel_uris()]

    async def on_read_resource(
        self,
        context: MiddlewareContext[mt.ReadResourceRequestParams],
        call_next: CallNext[mt.ReadResourceRequestParams, ResourceResult],
    ) -> ResourceResult:
        """Read the resource, unless it is a builder's panel and the person may not build."""
        if str(context.message.uri) in panel_uris() and not self._builds():
            raise ResourceError(NOT_A_BUILDER)
        return await call_next(context)

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        """Run a builder's tool for a builder, within its deadline, which its thread, if any,
        inherits, and refuse it to anyone else. Any other tool runs as it is."""
        if context.message.name not in self.tools:
            return await call_next(context)
        # A token that names no person is refused in its own words, such as a newcomer's, who
        # chooses a login first.
        person = caller(self.apps)
        if not may(person, Right.BUILD):
            raise ToolError(NOT_A_BUILDER)
        with self.apps.builder_call():
            return await call_next(context)


def owned_app(apps: Apps, app: str) -> tuple[str, str]:
    """The caller's login and the name of their app, named alone or as their own owner/name:
    an app of anyone else's is refused."""
    mine = caller(apps).login
    owner, slash, name = app.strip().rpartition("/")
    if not slash:
        return mine, name
    if owner != mine:
        raise ToolError(
            f"Only {owner} builds {app}. Name one of your own apps, alone or as "
            f"{mine}/<name>: list_apps lists them."
        )
    return mine, name


def builder_tool(
    mcp: FastMCP,
    names: set[str],
    refusals: tuple[type[Exception], ...] = (),
    output_schema: Any = None,
    **options: Any,
) -> Callable[[Any], Any]:
    """Register a tool on `mcp`, kept among the builder's, `names`, for `BuildersOnly`, and
    answer what its body raises as the assistant reads it: a refusal, a `BuilderError` or one
    of `refusals`, in its own words, a start it waited for too long in the start's, and anything
    else as a crash. An object's schema would say only that it is one, so a tool that answers
    one leaves it out: its answer still carries the object as structured content. Its
    description, its docstring's unless given, is one paragraph: a docstring's line breaks are
    only the source's."""

    def named(function: Any) -> Any:
        name = options.get("name") or function.__name__
        names.add(name)

        @wraps(function)
        async def answered(*args: Any, **kwargs: Any) -> Any:
            try:
                return await function(*args, **kwargs)
            except ToolError:
                raise
            except (BuilderError, OverBudget, *refusals) as error:
                raise ToolError(str(error)) from error
            except SandboxStarting as error:
                raise ToolError(SANDBOX_STARTING) from error
            except AppStarting as error:
                raise ToolError(APP_STARTING) from error
            except Exception as error:
                raise crashed(name, error) from None

        # A made function's own, which `wraps` leaves behind: see `add_builder`'s steps.
        answered.__annotations__ = dict(function.__annotations__)
        described = " ".join((options.get("description") or function.__doc__ or "").split())
        made = Tool.from_function(
            answered, output_schema=output_schema, **{**options, "description": described}
        )
        mcp.add_tool(made)
        return answered

    return named


def add_builder(
    mcp: FastMCP,
    apps: Apps,
    core: Builder,
    limits: Limits | None = None,
    interpreter: Interpreter | None = None,
) -> frozenset[str]:
    """Add the builder's tools and its upload panel to `mcp`, and give the tools' names, for
    `BuildersOnly` to keep them to the people who may build. The server draws screens with the
    renderer it serves itself. With `limits`, each step that runs in the owner's sandbox counts
    against their runs per hour. `build_app` runs its programs with `interpreter`, by default
    in the owner's sandbox, counted as its time."""
    names: set[str] = set()
    runs = interpreter or CallerSandbox(apps)
    tool = partial(builder_tool, mcp, names)

    owned = partial(owned_app, apps)

    async def run(action: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a `Builder` method in one of the builder's own worker threads."""
        call = partial(action, *args, **kwargs)
        return await anyio.to_thread.run_sync(call, limiter=apps.builder_calls)

    def noticed(content: list[Any], notice: str | None) -> list[Any]:
        """A preview tool's content, then what to say about the preview, if anything."""
        return [*content, notice] if notice is not None else content

    def in_sandbox(login: str, app: str | None = None) -> None:
        """Let a call that isn't a step of its own into the owner's sandbox: a try on `app`'s
        preview is a run when it starts the preview, and a screen's call never is."""
        if app is None:
            admit(apps, limits, login, runs=False)
        else:
            admit_try(core, limits, login, app)

    def shown_pictures(app: str, given: dict[str, Any], made: Any) -> ToolResult:
        """What take_screenshots answers: each picture after the line that names it."""
        shots: list[Picture] = made[0]
        role, theme = given["role"], given["theme"]
        content: list[Any] = []
        dark = in_theme(theme)
        for picture in shots:
            note = cut_note(
                app, picture.view, role, picture.width, theme, picture.height, picture.shown
            )
            line = f"{picture_name(picture, theme)}: {note}"
            content.append(line.rstrip())
            content.append(Image(data=picture.png, format="png"))
        content.append(
            "Look at each screenshot. If something looks wrong, fix the view and take them again."
            + ("" if dark else ' Before you publish, take them once with theme="dark" too.')
        )
        return ToolResult(content=blocks(noticed(content, made[1])))

    def shown_click(app: str, given: dict[str, Any], tried: ViewTried) -> ToolResult:
        """What try_view answers: what the clicks did, then the view's picture."""
        view, role, width, theme = (given[key] for key in ("view", "role", "width", "theme"))
        text = [_try_view_text(view, role, width, theme, given["steps"], tried)]
        text += [cut_note(app, view, role, width, theme, tried.height, png_height(tried.png))]
        text = noticed([line for line in text if line], tried.notice)
        return ToolResult(content=blocks(["\n".join(text), Image(data=tried.png, format="png")]))

    # How a step's tool answers what it made, when not as it is.
    shown: dict[str, Callable[[str, dict[str, Any], Any], Any]] = {
        "screenshot": shown_pictures,
        "click": shown_click,
    }

    def step_tool(step: Step) -> None:
        """Add the tool that makes `step`: it takes the app, unless the step needs none, then
        the step's own arguments."""
        assert step.tool is not None

        async def made(**given: Any) -> Any:
            if step.on_app:
                login, app = owned(given.pop("app"))
            else:
                # Only the steps that act on an app reach the sandbox.
                assert not step.sandbox
                login, app = "", ""
            if step.sandbox:
                admit(apps, limits, login, runs=True)
            result = await run(step.run, core, login, app, **given)
            answer = shown.get(step.name)
            return result if answer is None else answer(app, given, result)

        app = inspect.Parameter("app", inspect.Parameter.KEYWORD_ONLY, annotation=App)
        parameters = [app] if step.on_app else []
        signature = inspect.signature(step.run)
        for one in list(signature.parameters.values())[3:]:
            parameters.append(one.replace(kind=inspect.Parameter.KEYWORD_ONLY))
        returns = signature.return_annotation
        made.__signature__ = inspect.Signature(  # ty: ignore[missing-attribute]
            parameters, return_annotation=returns
        )
        made.__annotations__ = {one.name: one.annotation for one in parameters} | {
            "return": returns
        }
        made.__name__ = step.tool.name
        tool(
            name=step.tool.name,
            title=step.tool.title,
            annotations=step.tool.annotations,
            description=step.does,
        )(made)

    for step in STEPS.values():
        if step.tool is not None:
            step_tool(step)

    @mcp.resource(
        panel_uri(),
        name="Cliquet upload",
        description="Where the person uploads a data file to the draft.",
        mime_type=views.MIME_TYPE,
    )
    def upload_panel() -> str:
        return panel_html()

    @tool(title="Ask for a data file", annotations=READS, meta={"ui": {"resourceUri": panel_uri()}})
    async def ask_for_data_file(
        app: App, path: Annotated[str, Field(description="Such as data/ledger.beancount.")]
    ) -> CallToolResult:
        """Let the person upload a data file to the draft, without you copying it: in the
        conversation, or from the link it gives."""
        asked = await run(core.ask_for_file, *owned(app), path)
        if draws_screens():
            how = (
                "The person now sees a panel in the conversation where they choose the file and "
                "upload it. Once it is in, the panel sends you its path and size, or asks the "
                "person to tell you. If it doesn't open their file chooser, give them the link "
                "instead."
            )
        else:
            how = "Give the person this link."
        asked["next"] = f"{how} {asked['next']}"
        return answer(json.dumps(asked, indent=2), asked)

    @tool(title="Upload a data file", annotations=WRITES, meta={"ui": {"visibility": ["app"]}})
    async def upload_file(
        app: str,
        path: str,
        size: Annotated[int, Field(ge=0)],
        offset: Annotated[int, Field(ge=0)],
        data: str,
        upload: str | None = None,
    ) -> CallToolResult:
        """Used by the panel ask_for_data_file shows. Don't call it yourself."""
        # The panel sends the file in parts: `size` is the whole file's, in bytes, `offset`
        # where this part starts, `data` the part in base64, and `upload` the id the first
        # part's answer gave. The last part puts the file in the draft.
        login, app = owned(app)
        # The file passes through the host, never through the model: a client that draws no
        # panel may still list the tool to its model, which would retype the person's data.
        if not draws_screens():
            raise ToolError(
                "upload_file is for the panel ask_for_data_file shows. Give the person the link "
                "from ask_for_data_file instead."
            )
        taken = await run(core.upload_file, login, app, path, size, offset, data, upload)
        if taken["done"]:
            text = f"{path} is in the draft: {size:,} bytes."
        else:
            text = f"{taken['received']:,} of {size:,} bytes received."
        return answer(text, taken)

    @tool(title="Delete an app", annotations=idempotent(DESTROYS))
    async def delete_app(
        app: App, confirm: Annotated[str, Field(description="The app's name again.")]
    ) -> dict[str, Any]:
        """Delete an app for good, with its data, history, draft and shares: keep a copy first
        from read_app_overview's download_url. Only when the person asks."""
        return await run(core.delete_app, *owned(app), confirm)

    @tool(
        title="Read the docs on building",
        annotations=READS,
        description='The guides and examples: docs() the steps, docs("views") a guide, '
        'docs("views", "Charts") a section, docs("ledger", "app.py") a file, '
        'docs(search="data grid") the parts with every word.',
    )
    async def docs(
        topic: Topic | None = None,
        part: Annotated[str | None, Field(description="A heading, or a file.")] = None,
        search: Annotated[str | None, Field(description="Words.")] = None,
    ) -> str:
        return await run(core.docs, topic, part, search)

    @tool(title="Build an app", annotations=DESTROYS, description=BUILD_APP)
    async def build_app(
        app: App,
        code: Annotated[
            str | None, Field(description="Python over builder and app: its last line answers.")
        ] = None,
        files: Annotated[
            dict[str, str] | None, Field(description="Each path's whole text, written first.")
        ] = None,
        edits: Annotated[
            list[Annotated[dict[str, Any], WithJsonSchema(EDIT)]] | None,
            Field(description="Then these, each as builder.edit_file takes its arguments."),
        ] = None,
        role: Annotated[str | None, Field(description="The role app's calls act as.")] = None,
    ) -> ToolResult:
        login, name = owned(app)
        built = await run(build, core, runs, limits, login, name, code, files, edits or [], role)
        content: list[str | Image] = [*answer_texts(built)]
        for line, png in built.pictures:
            content += [line, Image(data=png, format="png")]
        return ToolResult(content=blocks(content), is_error=built.stopped is not None)

    @tool(title="Try a call on the preview", annotations=WRITES)
    async def try_call(
        app: App,
        tool: Annotated[
            str, Field(description="An action, a query, or a built-in tool such as app_history.")
        ],
        role: Role = None,
        arguments: Arguments = None,
    ) -> dict[str, Any]:
        """Call one of the app's actions or queries on the preview, which keeps what it changes."""
        login, app = owned(app)
        in_sandbox(login, app)
        return await run(core.try_call, login, app, tool, arguments, role)

    @tool(
        title="Show a view of the preview",
        annotations=idempotent(WRITES),
        meta={"ui": {"resourceUri": views.renderer_uri()}},
    )
    async def preview_app(
        app: App, view: FirstView = None, role: Role = None, arguments: Arguments = None
    ) -> CallToolResult:
        """Show a draft's view to the person in the conversation, on the preview."""
        login, app = owned(app)
        in_sandbox(login, app)
        shown, notice = await run(core.show_preview, login, app, view, role, arguments)
        if not draws_screens():
            text = (
                "This assistant can't draw views. Use take_screenshots to look at the view "
                "yourself, and try_view to click through it. The person can also open the "
                "preview's link from start_preview in their browser."
            )
            return answer("\n\n".join(noticed([text], notice)))
        text = (
            f"The person now sees the view {shown['view']} of the draft, on the preview. They "
            "can click "
            "through it: what they change is kept in the preview, not in the live app. "
            "Don't repeat what it shows."
        )
        return answer("\n\n".join(noticed([text], notice)), shown)

    @tool(
        title="Call the preview from a view",
        annotations=WRITES,
        meta={"ui": {"visibility": ["app"]}},
    )
    async def preview_call(
        preview: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        role: str | None = None,
        # A digest of the app.py that laid the view out. Missing only from a screen shown
        # before servers asked for it, whose preview ended.
        app_py: str = "",
    ) -> ToolResult:
        """Used by a view shown with preview_app. Don't call it yourself."""
        # One call from the view, on the preview it was shown on, as the role it was shown
        # as: `tool` is the app tool it calls, or the view it lays out again.
        login = caller(apps).login
        in_sandbox(login)
        result = await run(core.preview_call, login, preview, app_py, tool, arguments, role)
        text = "\n".join(part.text for part in result.content if isinstance(part, TextContent))
        if result.is_error:
            raise ToolError(text)
        return ToolResult(
            content=list(result.content), structured_content=result.structured_content
        )

    return frozenset(names)


# What build_app says it does: a model reads it in every conversation, and docs() the rest.
BUILD_APP = (
    "Write the draft's files, then run a Python program over builder, the builder's functions, "
    "and app, the draft's actions and queries on its preview as role. files and edits are "
    "written first, all or nothing: put code there, never in the program's strings. The "
    "program's last expression is the answer, and what it prints follows it. A function that "
    "can't do what was asked raises ValueError saying what to call next. builder has "
    f"{functions_text()}. docs() teaches them. If the call timed out, call builder.overview() "
    "to see what it did."
)


# What a tool answers once its call's deadline passed while it waited for a start, which goes on.
APP_STARTING = (
    "The app is still starting, which can take a few minutes after a deploy. "
    "Call the same tool again in a minute: the start goes on meanwhile."
)
SANDBOX_STARTING = (
    "Your sandbox is still starting, which can take a few minutes after a deploy. "
    "Call the same tool again in a minute: the start goes on meanwhile."
)


def blocks(parts: Sequence[str | Image]) -> list[TextContent | Image]:
    """A tool's content, each text its own block: FastMCP sends a list of plain strings as one
    JSON text, `["..."]`, which a model reads as code."""
    return [
        TextContent(type="text", text=part) if isinstance(part, str) else part for part in parts
    ]


def crashed(name: str, error: Exception) -> ToolError:
    """What a builder's tool, `name`, answers for a crash: logged as unexpected under an id
    the assistant is given with Cliquet's fixed words, never the crash's text."""
    error_id = report_unexpected(error, f"the builder's tool {name} failed: {described(error)[1]}")
    return ToolError(
        "Cliquet failed on this call, not the app. Try again in a moment. If it fails again, "
        f"give the person error {error_id} for the server's operator: read_error can't read it."
    )


def _try_view_text(
    view: str, role: str | None, width: int, theme: Theme, steps: list[Any], tried: Any
) -> str:
    lines = [
        f"{view}, as {role or 'everyone'}, at {width} pixels{in_theme(theme)}, "
        f"after {len(steps)} steps.",
        "",
    ]
    if tried.calls:
        lines.append("The view made these calls, on a copy of the preview's data:")
        for number, call in enumerate(tried.calls, 1):
            result = call["result"]
            if call["error"] is not None:
                outcome = f"refused or failed: {call['error']}"
            elif isinstance(result, dict) and result.get("screen") == FORMAT:
                # A view laid out again: its screen is the picture, not text.
                outcome = f"laid out again with {_short(result.get('arguments') or {})}"
            else:
                outcome = f"done {_short(result)}"
            lines.append(f"{number}. {call['tool']} {_short(call['arguments'])}: {outcome}")
    else:
        lines.append("The view made no call.")
    lines += ["", f"Error: {tried.error}" if tried.error else "No error.", ""]
    if tried.kept:
        lines.append("Its calls that change data, on the preview:")
        for one in tried.kept:
            if not one["made"]:
                outcome = "not made again"
            else:
                kept = "kept in the preview" if one["ok"] else "not kept"
                outcome = f"made again with the same arguments, {kept}"
            text = shortened(one["text"], 400)
            lines.append(f"{one['call']}. {one['tool']}: {outcome}: {text}")
    else:
        lines.append("The view called no action that changed data. The preview is as it was.")
    return "\n".join(lines)


def _short(value: Any) -> str:
    return shortened(json.dumps(value, ensure_ascii=False), 400)
