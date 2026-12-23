"""The builder's tools, thin over `Builder`, served on the person's endpoint to the people
who may build: `build_app`, which runs a program over the builder's steps, and the few tools a
program can't replace. `add_builder` adds them to a FastMCP server, and `BuildersOnly` keeps
them to those people."""

from collections.abc import Callable, Collection, Sequence
from functools import partial, wraps
from typing import Annotated, Any

import mcp_types as mt
from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError, ToolError
from fastmcp.resources import Resource, ResourceResult
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import Tool, ToolResult
from mcp_types import CallToolRequestParams, CallToolResult
from pydantic import Field, WithJsonSchema

from cliquet import views
from cliquet.errors import described, report_unexpected
from cliquet.execution import Interpreter
from cliquet_server.apps import Apps, AppStarting, SandboxStarting
from cliquet_server.arguments import App, Arguments, Role
from cliquet_server.callers import caller, token_newcomer
from cliquet_server.db import Right, may
from cliquet_server.limiter import Limits
from cliquet_server.sandbox_time import OverBudget
from cliquet_server.settings import Settings
from cliquet_server.tooling import (
    DESTROYS,
    READS,
    WRITES,
    fault,
    idempotent,
)

from .core import Builder
from .docs import Topic
from .errors import BuilderError
from .panel import panel_html, panel_uri, panel_uris
from .programs import functions_text
from .steps import STEPS
from .tools import BuilderTools

# Follows the person's endpoint's own instructions, for a person who may build.
INSTRUCTIONS = """\
The person may also build apps here, with build_app: one call writes a draft's files, then runs \
a program over the builder's functions, such as builder.check(), and the draft's own on its \
preview. Nothing is live until builder.publish(remark). Start with docs(). The draft's \
functions, builder.click, builder.screenshot and preview_app use the preview, which the first of \
them starts; execute and show_app use the live app's data. When the person has data of their \
own, call ask_for_data_file; never retype it. Publish an app, delete one, or discard a draft \
only once the person agreed: before a publish, show them what builder.check() says it changes."""

# One of build_app's edits, as its tool lists it: edit_file's arguments, path, old then new.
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
    """True when this server has a way to know who is building: a sign-in, or the app it is
    embedded in, which makes each person's account."""
    return settings.dev_login is not None or settings.auth in ("oidc", "embed")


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
    builder: Builder,
    limits: Limits | None = None,
    interpreter: Interpreter | None = None,
) -> frozenset[str]:
    """Add the builder's tools and its upload panel to `mcp`, and give the tools' names, for
    `BuildersOnly` to keep them to the people who may build. The server draws screens with the
    renderer it serves itself. `limits` and `interpreter` are `BuilderTools`'s."""
    core = BuilderTools(apps, builder, limits, interpreter)
    # A tool's description that promises a web page is its docstring, else the one given here.
    pages = core.pages
    names: set[str] = set()
    tool = partial(builder_tool, mcp, names)

    @mcp.resource(
        panel_uri(),
        name="Cliquet upload",
        description="Where the person uploads a data file to the draft.",
        mime_type=views.MIME_TYPE,
    )
    def upload_panel() -> str:
        return panel_html()

    @tool(
        title="Ask for a data file",
        annotations=READS,
        meta={"ui": {"resourceUri": panel_uri()}},
        description=None
        if pages
        else "Let the person upload a data file to the draft, without you copying it: in the "
        "conversation.",
    )
    async def ask_for_data_file(
        app: App, path: Annotated[str, Field(description="Such as data/ledger.beancount.")]
    ) -> CallToolResult:
        """Let the person upload a data file to the draft, without you copying it: in the
        conversation, or from the link it gives."""
        return await core.ask_for_data_file(app, path)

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
        return await core.upload_file(app, path, size=size, offset=offset, data=data, upload=upload)

    @tool(
        title="Delete an app",
        annotations=idempotent(DESTROYS),
        description=None
        if pages
        else "Delete an app for good, with its data, history, draft and shares. Only when the "
        "person asks.",
    )
    async def delete_app(
        app: App, confirm: Annotated[str, Field(description="The app's name again.")]
    ) -> dict[str, Any]:
        """Delete an app for good, with its data, history, draft and shares: keep a copy first
        from builder.overview()'s download_url. Only when the person asks."""
        return await core.delete_app(app, confirm)

    @tool(
        title="Read the docs on building",
        annotations=READS,
        description='The guides and examples: docs() the steps, docs("views") a guide, '
        'docs("charts", "Charts") a section, docs("ledger", "app.py") a file, '
        'docs(search="data grid") the parts with every word, or the most of them, by guide '
        'with their headings, and docs("views", search="grid") the guide\'s outline with them.',
    )
    async def docs(
        topic: Topic | None = None,
        part: Annotated[str | None, Field(description="A heading, or a file.")] = None,
        search: Annotated[str | None, Field(description="Words.")] = None,
    ) -> str:
        return await core.docs(topic, part, search)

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
        return await core.build_app(app, code=code, files=files, edits=edits, role=role)

    @tool(
        title="Show a view of the preview",
        annotations=idempotent(WRITES),
        meta={"ui": {"resourceUri": views.renderer_uri()}},
        description=None
        if pages
        else "Show a draft's view to the person in the conversation, on the preview.",
    )
    async def preview_app(
        app: App, view: FirstView = None, role: Role = None, arguments: Arguments = None
    ) -> CallToolResult:
        """Show a draft's view to the person in the conversation, on the preview. A host
        that draws no views gets the preview's page."""
        return await core.preview_app(app, view=view, role=role, arguments=arguments)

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
        # An action's, which a screen gives beside its arguments.
        request_id: str | None = None,
    ) -> ToolResult:
        """Used by a view shown with preview_app. Don't call it yourself."""
        return await core.preview_call(
            preview, tool, arguments=arguments, role=role, app_py=app_py, request_id=request_id
        )

    return frozenset(names)


# What build_app says it does: a model reads it in every conversation, and docs() the rest.
# Some hosts never give the model the builder's instructions, so their rules are here too.
BUILD_APP = (
    "Build an app. Start with docs(): it gives the steps. Each call writes files and edits "
    "first, all or nothing: put code there, never in the program's strings. Then it runs code, "
    "a Python program over builder, the builder's functions, app, the draft's actions and "
    "queries on its preview as role, and cliquet, its built-ins there. Its last expression is "
    "the answer, and what it prints follows. A function that can't do what was asked raises "
    f"ValueError saying what to call next. builder has {functions_text()}. execute and show_app "
    "use the live app. For the person's own data, call ask_for_data_file: never retype it. "
    "Publish, delete or discard only once the person agreed, after telling them what "
    "builder.check() says it changes. If a call timed out, builder.overview() says what it did."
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


def crashed(name: str, error: Exception) -> ToolError:
    """What a builder's tool, `name`, answers for a crash: logged as unexpected under an id
    the assistant is given with Cliquet's fixed words, never the crash's text."""
    error_id = report_unexpected(error, f"the builder's tool {name} failed: {described(error)[1]}")
    return ToolError(fault(error_id, ": builder.read_error can't read it"))
