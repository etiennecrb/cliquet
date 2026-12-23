"""An app's MCP server: one app, one caller, a program over the app's functions, its views as
MCP Apps.

An agent uses the app with `execute`, a short Python program over the app's functions, and
shows the person its views, each a tool. Screens call the app through `screen_call`, which
hosts don't show their model. `AppServer.call` also answers each of the app's actions, queries
and views by name, and `AppServer.call_built_in` Cliquet's built-ins, for the server's own
pages and the builder.

The server only uses the runtime's public methods, so a Cliquet server can later put a
remote executor behind the same methods.
"""

import asyncio
import copy
import logging
import secrets
import signal
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any

import anyio
import mcp_types as types
from mcp.server.apps import client_supports_apps
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import MCPError

from cliquet import __version__, json_schema, programs, results, tools, views
from cliquet.arguments import takes_text, unknown_text
from cliquet.built_ins import BuiltIns
from cliquet.context import Caller
from cliquet.errors import (
    AppError,
    AppFailed,
    Denied,
    Refused,
    SafeError,
    described,
    report_unexpected,
    shown,
    with_article,
)
from cliquet.execution import Interpreter, Lost, Program
from cliquet.functions import NAME, app_functions
from cliquet.inputs import Inputs, Upload
from cliquet.instructions import server_instructions, summary
from cliquet.outcomes import WrongArguments
from cliquet.roles import access
from cliquet.runtime import (
    A_REFERENCE,
    NO_FILES,
    Committed,
    Handling,
    InvalidArguments,
    OldData,
    Refusal,
    Runtime,
    TooLarge,
    claim_answer,
)
from cliquet.store import GitFailed, StoreError
from cliquet.tools import (
    CLAIMS,
    CLIQUET,
    EXECUTE,
    FORM_REMARK,
    INBOX_ADD,
    INBOX_FILE,
    INBOX_PAGE,
    REMARK,
    REQUEST_ID,
    SCREEN_CALL,
    SCREEN_KINDS,
    TRANSACTION,
    UNCHANGED,
)
from cliquet.transactions import NoSuchTransaction, TransactionEnded
from cliquet.words import listed

_log = logging.getLogger(__name__)

# How a server keeps an error of the app's code for the app's owner: given the caller, the tool
# called, the error's id and its text with its traceback, it returns the sentence that tells a
# caller where the owner reads them, or None when it kept nothing.
type KeepError = Callable[[Caller, str, str, str], str | None]

# What lets a server's client make one call, of a tool or a read of a resource, by its name: it
# yields None to go ahead, and the call runs inside it, or the sentence that refuses the call.
type Admit = Callable[[str], AbstractAsyncContextManager[str | None]]

_WRITE = types.ToolAnnotations(
    read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False
)
_READ = types.ToolAnnotations(read_only_hint=True, open_world_hint=False)
# An action that says it removes what one call can't add back. Neither is idempotent: only
# the same `request_id` makes a call safe to repeat, which a hint can't say.
_DESTROY = types.ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False
)


@asynccontextmanager
async def _admit_all(name: str) -> AsyncGenerator[str | None]:
    """Let every call through: a server given no `admit`."""
    yield None


@dataclass(frozen=True)
class Hosting:
    """What a server that hosts many people's apps gives each app's server. A person who serves
    their own copy of an app, with `cliquet serve`, needs none of it."""

    keep_error: KeepError | None = None
    """Keeps the errors of the app's code for the app's owner."""
    admit: Admit = _admit_all
    """Lets each call of an MCP client through, or refuses it: not those made with `call`."""
    limiter: anyio.CapacityLimiter | None = None
    """Lends the worker thread a call over MCP runs in, else one of anyio's default ones."""
    icons: list[types.Icon] | None = None
    """What a client shows for the app's server, in its `serverInfo`, with `website_url`."""
    website_url: str | None = None
    files: Inputs | None = None
    """Keeps the references to the files a person uploads for an action: a server without it
    takes no file."""
    upload_pages: bool = True
    """Whether the server has web pages, where a file is uploaded. Without them, an MCP client
    is refused `ask_for_file`: only the upload panel of the person's own assistant, which
    relays the call with `call`, takes the file."""
    handlers_held: Callable[[str | None, str], str | None] | None = None
    """Says why a kind's handler may not run now on an item added, given the person whose
    program adds it, or None for the server's own page, and the item's key: the item keeps it
    as its refusal (`Runtime.inbox_add`)."""
    screen_meta: Callable[[AppServer], dict[str, Any]] | None = None
    """Gives what the screens an MCP client is answered carry in their `_meta`, such as the
    app's bar: not those `call` answers."""


_NO_HOSTING = Hosting()


class AppServer:
    """An MCP server for one app and one caller."""

    def __init__(
        self,
        runtime: Runtime,
        caller: Caller,
        instructions: str = "",
        *,
        agent: str | None = None,
        person: str | None = None,
        interpreter: Interpreter | None = None,
        hosting: Hosting = _NO_HOSTING,
    ) -> None:
        """Serve `runtime` for `caller`, with the author's `instructions`. `agent`, the name of
        the API token the caller connected with, is kept with each change, for the history.
        `interpreter` runs the programs `execute` takes, in the sandbox of `person`, the
        caller's login, by default their id: a server without it has no `execute`. `hosting` is
        what a server of many people's apps gives it."""
        self.runtime = runtime
        self.caller = caller
        self.agent = agent
        self.person = person or caller.id
        self.interpreter = interpreter
        self._hosting = hosting
        self.files = hosting.files
        self.limiter = hosting.limiter
        # Only the app's owner reads the text of an error in the app's code.
        self._owner = runtime.is_owner(caller)
        manifest = runtime.manifest
        self._access = access(manifest, caller.role, owner=self._owner)
        self._actions = self._access.actions
        self._queries = self._access.queries
        self._views = self._access.views
        # The caller's actions that take a file, each with its file argument.
        self._file_arguments = tools.file_actions(self._access)
        # The queries whose answer is wrapped as {"result": ...}, by their output schema alone,
        # so each answers in one shape (`results.wraps`).
        self._wrapped = {
            name: results.wraps(spec["output_schema"]) for name, spec in self._queries.items()
        }
        # A role that may call an action may check its changes in a transaction.
        self._transactions = self._access.writes
        # The built-ins this caller gets: a program calls them as functions of `cliquet`, and
        # only `ask_for_file` is a tool.
        self._built_ins = BuiltIns(
            runtime,
            caller,
            self._access,
            agent=agent,
            files=hosting.files,
            handling=self._handling(None),
        )
        # Every view is drawn by one page, Cliquet's renderer, served as an MCP App.
        self._renderer = views.renderer_uri() if self._views else None
        # What a program of this caller's may call, and the text that says it.
        self.functions = (
            None if interpreter is None else app_functions(manifest, caller.role, owner=self._owner)
        )
        self._greeted = False
        self.tools = self._build_tools()
        self._listed = {tool.name for tool in self.tools}
        self.server = Server(
            manifest["name"],
            version=f"cliquet {__version__}",
            # The app's name as people read it, which a client may show: a manifest made by an
            # SDK before titles has none.
            title=manifest.get("title"),
            description=summary(manifest),
            instructions=server_instructions(
                manifest, caller, instructions, self._access, upload_pages=hosting.upload_pages
            ),
            on_list_tools=self._list_tools,
            on_call_tool=self._call_tool,
            on_list_resources=self._list_resources if self._views else None,
            on_read_resource=self._read_resource if self._views else None,
            icons=hosting.icons,
            website_url=hosting.website_url,
        )
        if self._views:
            self.server.extensions[views.EXTENSION] = {}

    # Tools

    def _build_tools(self) -> list[types.Tool]:
        """The caller's tools: one per view, the screens' `screen_call`, `execute`, and
        `ask_for_file` for a role with an action that takes a file."""
        offered = []
        for view in self._views.values():
            if tools.view_problem(view) is not None:
                # From a version kept before its name, or an argument's, was Cliquet's: it
                # isn't offered, and the app's errors say why. Its screens still lay it out.
                continue
            offered.append(
                types.Tool(
                    name=view["name"],
                    # The wording of its tab, when the app chose one.
                    title=view.get("title"),
                    description=view["description"],
                    input_schema=self._inputs(view["input_schema"]),
                    annotations=_READ,
                    meta={"ui": {"resourceUri": self._renderer}},
                )
            )
        if self._views:
            offered.append(self._screen_call_tool())
        if self.functions is not None:
            offered.append(
                types.Tool(
                    name=EXECUTE,
                    title="Run a program",
                    description=programs.description(self.functions.text),
                    input_schema=self._execute_schema(),
                    # It may call any action the role may, a destructive one too.
                    annotations=_DESTROY,
                )
            )
        asks = self._built_ins.tools.get(tools.ASK_FOR_FILE)
        if asks is not None:
            offered.append(
                types.Tool(
                    name=asks.name,
                    description=asks.description,
                    input_schema=asks.schema(self._access),
                    annotations=_READ,
                )
            )
        return offered

    def _screen_call_tool(self) -> types.Tool:
        """The tool the app's screens call it with, which a host never shows its model."""
        return types.Tool(
            name=SCREEN_CALL,
            title="Call the app from a screen",
            description="Used by the app's screens. Don't call it yourself.",
            input_schema=_SCREEN_CALL_SCHEMA,
            annotations=_WRITE,
            meta={"ui": {"visibility": ["app"]}},
        )

    def _inputs(self, schema: dict[str, Any]) -> dict[str, Any]:
        """A view's tool's input schema: the view's own arguments, then `transaction` for a
        role that may use transactions, the one argument Cliquet adds to a view's tool."""
        schema = copy.deepcopy(schema)
        properties = schema.setdefault("properties", {})
        if self._transactions:
            properties[TRANSACTION] = tools.TRANSACTION_SCHEMA
        return schema

    def takes(self, name: str) -> dict[str, Any] | None:
        """The input schema of the caller's action, query or view `name`: an action's and a
        query's own arguments, and a view's tool's: None if there is none. A screen's call
        gives Cliquet's beside an action's or a query's arguments, never among them."""
        if name in self._views:
            return self._inputs(self._views[name]["input_schema"])
        found = self._actions.get(name) or self._queries.get(name)
        return None if found is None else found["input_schema"]

    @property
    def adds(self) -> dict[str, dict[str, Any]]:
        """The kinds of inbox item the caller may add, by name: those whose `add` holds its
        role, or every one for the app's owner."""
        return self._access.adds

    @property
    def handles(self) -> dict[str, dict[str, Any]]:
        """The kinds of inbox item the caller may read, claim and complete, by name: those
        whose `roles` holds its role, or every one for the app's owner."""
        return self._access.handles

    @property
    def views(self) -> list[types.Tool]:
        """The tools of the caller's views, in the app's order."""
        return [tool for tool in self.tools if tool.name in self._views]

    async def _list_tools(
        self, ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        self._greet(ctx)
        return types.ListToolsResult(tools=self.tools)

    def _greet(self, ctx: Any) -> None:
        """Log once which client connected, and whether it draws screens."""
        if self._greeted:
            return
        self._greeted = True
        client = getattr(ctx.session.client_params, "client_info", None)
        who = f"{client.name} {client.version}" if client else "a client"
        screens = ""
        if self._views:
            draws = "draws" if client_supports_apps(ctx) else "doesn't say it draws"
            screens = f", which {draws} screens"
        _log.info("%s: connected to %s%s.", self.runtime.manifest["name"], who, screens)

    # Screens

    async def _list_resources(
        self, ctx: Any, params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        assert self._renderer is not None
        resource = types.Resource(
            uri=self._renderer,
            name="Cliquet screens",
            description="Draws the screens of this app.",
            mime_type=views.MIME_TYPE,
        )
        return types.ListResourcesResult(resources=[resource])

    async def _read_resource(
        self, ctx: Any, params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        uri = str(params.uri)
        async with self._hosting.admit(uri) as refused:
            if refused is not None:
                # Its words reach the client: a ValueError would be an internal error.
                raise MCPError(types.INVALID_REQUEST, refused)
            return self.read_resource(uri)

    def read_resource(self, uri: str) -> types.ReadResourceResult:
        """The page that draws the app's screens."""
        if uri != self._renderer:
            raise ValueError(f"there is no resource {uri}")
        page = types.TextResourceContents(
            uri=uri,
            mime_type=views.MIME_TYPE,
            text=views.renderer_html(),
        )
        return types.ReadResourceResult(contents=[page])

    # Calls

    async def _call_tool(
        self, ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        arguments = dict(params.arguments or {})
        draws = client_supports_apps(ctx)
        unlisted = self.unlisted(params.name)
        if unlisted is not None:
            return unlisted
        async with self._hosting.admit(params.name) as refused:
            if refused is not None:
                return results.error(refused)
            call = partial(self._client_call, params.name, arguments, draws)
            return await anyio.to_thread.run_sync(call, limiter=self.limiter)

    def _client_call(
        self, name: str, arguments: dict[str, Any], draws_screens: bool
    ) -> types.CallToolResult:
        """`call`, for an MCP client: a view's screen, by its tool or by `screen_call`, carries
        `screen_meta` in its `_meta`. Without upload pages, `ask_for_file` is refused."""
        if name == tools.ASK_FOR_FILE and not self._hosting.upload_pages:
            # A reference made here could never get its file: no page takes it.
            return results.error(f"Refused: {NO_UPLOAD_PAGE}")
        shows = name in self._views or (name == SCREEN_CALL and arguments.get("kind") == "view")
        result = self.call(name, arguments, draws_screens)
        meta = self._hosting.screen_meta
        if meta is None or not shows or results.screen_of(result) is None:
            return result
        return results.with_meta(result, meta(self))

    def unlisted(self, name: str) -> types.CallToolResult | None:
        """The answer to a client's call of a tool this caller isn't listed, such as one of the
        app's functions, which a program calls: None for a tool that is listed."""
        if name in self._listed:
            return None
        return results.error(self._no_tool(name))

    def _no_tool(self, name: str) -> str:
        """What a call of a tool that isn't this caller's answers."""
        if name in {*self._actions, *self._queries}:
            return (
                f"{name} is one of the app's functions, not a tool: call it as "
                f"`{NAME}.{name}(...)` in a program, with {EXECUTE}."
            )
        built_in = name.removeprefix(tools.PREFIX)
        if built_in in set(self._built_ins.tools) - {tools.ASK_FOR_FILE}:
            return (
                f"{name} is one of Cliquet's built-in functions, not a tool: call it as "
                f"`{CLIQUET}.{built_in}(...)` in a program, with {EXECUTE}."
            )
        role = f" for the role {self.caller.role}" if self.caller.role else ""
        names = listed([tool.name for tool in self.tools if tool.name != SCREEN_CALL])
        return f"There is no tool {name!r}{role}. The tools are {names}."

    def call(
        self,
        name: str,
        arguments: dict[str, Any],
        draws_screens: bool = False,
        *,
        advice: Callable[[str, str], str] | None = None,
        added: dict[str, Any] | None = None,
    ) -> types.CallToolResult:
        """Run one call and turn its outcome into a result an agent can act on: of one of the
        caller's tools, or, for the server's own pages and the builder, of one of the app's
        actions, queries and views by name, with Cliquet's arguments `added` beside its own, as
        a screen's call gives them: `transaction`, and an action's `request_id`, `remark` and
        `if_unchanged_since`. A client's call is checked with `unlisted` first.

        `draws_screens` says the client told us it shows MCP Apps. Without it, a view's
        tool answers with a line of text, not the screen. When the app's code fails, the app's
        owner gets its text, and anyone else its type and an id; the log has both. `advice`
        gives, for a tool's name and the answer's text, what to add to the answer when the
        call's arguments don't fit the tool's schema, as a server that relays the call knows it.
        """
        try:
            return self._call(name, arguments, draws_screens, advice, dict(added or {}))
        except Exception as e:  # a fault of Cliquet or of the server
            return self._crashed(name, e)

    def call_built_in(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        advice: Callable[[str, str], str] | None = None,
    ) -> types.CallToolResult:
        """Run one of Cliquet's built-ins the caller gets, by its name, as a program calls it
        on `cliquet`, with the arguments Cliquet adds to it as a tool, for the server's own
        pages. An app's function of the same name is never called. `advice` is as `call`'s."""
        try:
            tool = self._built_ins.tools.get(name)
            if tool is None:
                return results.error(self._no_tool(name))
            arguments = dict(arguments)
            transaction = self._transaction(arguments) if tool.in_transaction else None
            if isinstance(transaction, types.CallToolResult):
                return transaction
            return self._run(name, arguments, False, transaction, advice, "built_in")
        except Exception as e:  # a fault of Cliquet or of the server
            return self._crashed(name, e)

    def inbox_add_from_page(
        self, kind: str, subject: str, text: str, files: Mapping[str, bytes]
    ) -> dict[str, Any] | str:
        """Add an item to the app's inbox from the server's own page, as `inbox_add` does, of
        `source` `page` and a fresh random id. Its files come in no message, so only the
        inbox's own limits bound them. Answer what `inbox_add` answers, or what went wrong,
        as `call_built_in` says it."""
        id = secrets.token_hex(16)

        def add() -> types.CallToolResult:
            added = self.runtime.inbox_add(
                self.caller,
                kind,
                INBOX_PAGE,
                id,
                subject,
                text,
                None,
                files,
                agent=self.agent,
                capped=False,
                handling=self._handling(None),
            )
            return results.as_json(added, added)

        try:
            answer = self._answered(INBOX_ADD, add, None, kind="built_in")
        except Exception as e:  # a fault of Cliquet, of the server or of the app's code
            answer = self._crashed(INBOX_ADD, e)
        if not answer.is_error:
            return answer.structured_content or {}
        return " ".join(part.text for part in answer.content if part.type == "text")

    def _handling(self, person: str | None) -> Handling:
        """What `Runtime.inbox_add` is told of a kind's handler, for an item a program of
        `person`'s adds, or the server's page with None: why it is held, and where the error
        of one that failed is kept for the app's owner, as any error of the app's code is."""
        hook, keep = self._hosting.handlers_held, self._hosting.keep_error
        return Handling(
            None if hook is None else partial(hook, person),
            None if keep is None else partial(keep, self.caller, INBOX_ADD),
        )

    def _crashed(self, name: str, error: Exception) -> types.CallToolResult:
        """The answer to a call of `name` the app's code failed (`AppFailed`), or a fault.
        A fault in Cliquet's own words, such as a sandbox that can't be reached, says so: the
        app's code isn't to blame, and when it `passes`, the call can be made again.

        Any other fault is Cliquet's own, as the app's code raises only `AppFailed`: the log
        has it as unexpected, and the caller is told of it as of the app's failure."""
        if isinstance(error, SafeError):
            said = f"Not done: {_sentence(str(error))} Nothing was changed."
            if error.passes:
                said += " Try again in a minute."
            return results.error(self.shown(name, error, said, said))
        kind, detail = described(error)
        text = f"The app failed: {detail}. Nothing was changed."
        if isinstance(error, AppFailed):
            told = self._app_failed(name, error, kind, text, "The app", ". Nothing was changed.")
            return results.error(told)
        app = self.runtime.manifest["name"]
        error_id = report_unexpected(error, f"{app} failed on {name}: {detail}")
        stand_in = f"The app failed with {with_article(type(error).__name__)}. Nothing was changed."
        return results.error(self.shown(name, error, text, stand_in, error_id=error_id))

    def _app_failed(
        self, name: str, error: Exception, kind: str | None, text: str, lead: str, tail: str
    ) -> str:
        """An error in the app's code, met in a call of `name`, as this caller may read it:
        `text` for the owner, and for anyone else `lead`, the error's `kind`, `tail` and an
        id."""
        failed = f"{lead} failed" if kind is None else f"{lead} failed with {with_article(kind)}"
        return self.shown(name, error, text, f"{failed}{tail}")

    def shown(
        self, name: str, error: Exception, text: str, stand_in: str, *, error_id: str | None = None
    ) -> str:
        """What this caller reads of an error met in a call of `name`, from the one helper
        that decides it. A server's `keep_error` gets the caller and `name` with it. The log
        has it under `error_id`, when given, or else under a new one."""
        keep = None
        if self._hosting.keep_error is not None:
            keep = partial(self._hosting.keep_error, self.caller, name)
        return shown(error, text, self._owner, stand_in, error_id=error_id, keep=keep)

    def _failed(self, name: str) -> str:
        """What an `AppError` means, by the kind of call that raised it."""
        if name in self._actions:
            return f"The action {name!r} failed. Nothing was changed"
        if name in self._views:
            return f"The screen {name!r} can't be shown. Its view has problems"
        if name in self._queries:
            return f"The query {name!r} failed"
        return f"The call {name!r} failed. Nothing was changed"

    def _call(
        self,
        name: str,
        arguments: dict[str, Any],
        draws_screens: bool,
        advice: Callable[[str, str], str] | None = None,
        added: dict[str, Any] | None = None,
    ) -> types.CallToolResult:
        added = {} if added is None else added
        if name == SCREEN_CALL:
            called = self._screen_called(arguments)
            if isinstance(called, str):
                return results.error(called)
            kind, name, arguments, added = called
        else:
            kind = self._kind(name)
            if kind == "view" and TRANSACTION in arguments:
                # A view's tool takes it among its arguments: no view's own may be named so.
                # A screen gives it beside them, so a kept view's own keeps its argument.
                added[TRANSACTION] = arguments.pop(TRANSACTION)
        transaction = None
        if kind in SCREEN_KINDS:
            transaction = self._transaction(added)
            if isinstance(transaction, types.CallToolResult):
                return transaction
        return self._run(name, arguments, draws_screens, transaction, advice, kind, added)

    def _kind(self, name: str) -> str | None:
        """What a call of `name` makes: one of Cliquet's own tools, which come first, the
        app's view, action or query, or None when the caller has none so named."""
        if name in (EXECUTE, tools.ASK_FOR_FILE) and name in self._listed:
            return "tool"
        kinds = {"view": self._views, "action": self._actions, "query": self._queries}
        return next((kind for kind, found in kinds.items() if name in found), None)

    def _transaction(self, arguments: dict[str, Any]) -> str | types.CallToolResult | None:
        """The transaction a call is made in, taken out of its `arguments`, or the answer that
        refuses it."""
        transaction = arguments.pop(TRANSACTION, None)
        if transaction is not None and not self._transactions:
            return results.error(
                "Your role only reads, so it has no transactions, and the call wasn't made. "
                f"Call it again without `{TRANSACTION}`."
            )
        if transaction is not None and not isinstance(transaction, str):
            return results.error(_TRANSACTION_ID)
        return transaction

    def _screen_called(
        self, arguments: dict[str, Any]
    ) -> tuple[str, str, dict[str, Any], dict[str, Any]] | str:
        """The kind and name of the app's action, query or view a screen calls with
        `screen_call`, its arguments, and Cliquet's beside them, its transaction and an
        action's request id, or what is wrong with the call, as the screen shows it under its
        button."""
        kind, name = arguments.get("kind"), arguments.get("name")
        given = arguments.get("arguments") or {}
        if kind not in SCREEN_KINDS or not isinstance(name, str) or not isinstance(given, dict):
            return (
                f"{SCREEN_CALL} takes the kind of call, one of {listed(list(SCREEN_KINDS))}, "
                "the name of the app's action, query or view, and its arguments as an object."
            )
        found = {"action": self._actions, "query": self._queries, "view": self._views}[kind]
        if name not in found:
            role = f" for the role {self.caller.role}" if self.caller.role else ""
            return f"The app has no {kind} {name!r}{role}: it may have changed. Open it again."
        added = {key: arguments[key] for key in (TRANSACTION, REQUEST_ID) if key in arguments}
        return kind, name, dict(given), added

    def _run(
        self,
        name: str,
        arguments: dict[str, Any],
        draws_screens: bool,
        transaction: str | None,
        advice: Callable[[str, str], str] | None = None,
        kind: str | None = None,
        added: dict[str, Any] | None = None,
    ) -> types.CallToolResult:
        """Run a call of `kind`, as `_dispatch` does, and turn what went wrong into an answer.
        One in a transaction starts its text with the transaction's id."""

        def dispatch() -> types.CallToolResult | None:
            return self._dispatch(name, arguments, draws_screens, transaction, kind, added)

        return self._answered(name, dispatch, transaction, advice, kind)

    def _answered(
        self,
        name: str,
        run: Callable[[], types.CallToolResult | None],
        transaction: str | None,
        advice: Callable[[str, str], str] | None = None,
        kind: str | None = None,
    ) -> types.CallToolResult:
        """`run` a call of `name`, of `kind`, and turn what went wrong into an answer, as
        `_run` does: a fault it leaves to its caller."""
        try:
            with self.runtime.app.until_deleted():
                result = run()
        except (NoSuchTransaction, TransactionEnded) as e:
            # About the transaction itself, which the answer already names.
            return results.error(str(e))
        except Refused as e:
            result = results.error(f"Refused: {e.message}")
        except Denied as e:
            result = results.error(f"Denied: {e}")
        except WrongArguments as e:
            # A built-in says what it takes itself: an app's function of its name is another.
            text = str(e) if kind == "built_in" else self._with_added(name, str(e))
            result = results.error(
                text if advice is None else f"{_sentence(text)} {advice(name, text)}"
            )
        except InvalidArguments as e:
            result = results.error(str(e))
        except GitFailed as e:
            # Git's own failure, never the app's code: the log has it as unexpected.
            stand_in = "Not done: the app's history couldn't be read or written."
            app = self.runtime.manifest["name"]
            error_id = report_unexpected(e, f"{app} failed on {name}: {described(e)[1]}")
            result = results.error(
                self.shown(name, e, f"Not done: {e}", stand_in, error_id=error_id)
            )
        except StoreError as e:
            result = results.error(f"Not done: {e}")
        except OldData as e:
            result = results.error(self._old_data(name, e))
        except TooLarge as e:
            # The owner can narrow the query: the size is kept for them, as an error is.
            result = results.error(self.shown(name, e, e.owner_text(), e.caller_text()))
        except AppFailed as e:
            result = self._crashed(name, e)
        except AppError as e:
            # A problem may quote what the app's code returned: it is the owner's to read.
            failed = self._failed(name)
            problems = "\n".join(f"- {p.message}" for p in e.problems)
            text = f"{failed}:\n{problems}"
            result = results.error(self.shown(name, e, text, f"{failed}."))
        if result is None:
            result = results.error(self._no_tool(name))
        if transaction is None:
            return result
        return results.inside(result, transaction)

    def _with_added(self, name: str, text: str) -> str:
        """The answer to arguments that don't fit the app's tool `name`, with what it takes
        said in full: the app's code names a view's own arguments, and the server adds
        `transaction`."""
        schema = self.takes(name)
        if schema is None:
            return text
        takes = list(json_schema.properties_of(schema))
        own = [key for key in takes if name not in self._views or key != TRANSACTION]
        first, *rest = text.split("\n")
        if first.startswith(f"{name} doesn't take "):
            first = first.replace(takes_text(own), takes_text(takes), 1)
        return "\n".join([first, *rest])

    def _dispatch(
        self,
        name: str,
        arguments: dict[str, Any],
        draws_screens: bool,
        transaction: str | None,
        kind: str | None,
        added: dict[str, Any] | None = None,
    ) -> types.CallToolResult | None:
        """Run a call of `kind`: one of Cliquet's built-ins (`built_in`) or own tools
        (`tool`), or the app's action, with Cliquet's arguments `added`, query or view. None
        when there is no such tool for this caller."""
        if kind == "built_in" or (kind == "tool" and name == tools.ASK_FOR_FILE):
            return self._built_ins.run(name, arguments, transaction)
        if kind == "tool" and self.interpreter is not None:
            return self._execute(arguments, self.interpreter)
        if kind == "action":
            added = added or {}
            outcome = self.runtime.call(
                self.caller,
                name,
                arguments,
                added.get(REQUEST_ID),
                transaction=transaction,
                # Kept in the commit for the history: the app's code never sees it. A form
                # gives it as its field `app_remark`, a name no argument of an app's may have.
                remark=added.get(REMARK, arguments.pop(FORM_REMARK, None)),
                if_unchanged_since=added.get(UNCHANGED),
                agent=self.agent,
                inputs=self._uploads(name, arguments),
            )
            return results.write_answer(outcome, self._actions[name]["output_schema"] is not None)
        if kind == "query":
            data, version = self.runtime.query_version(self.caller, name, arguments, transaction)
            structured = {"result": data} if self._wrapped[name] else data
            return results.query_answer(data, structured, version)
        if kind == "view":
            view = self._views[name]
            if not draws_screens:
                if transaction is not None:
                    # One that ended answers how, as for any other call.
                    self.runtime.check_transaction(self.caller, transaction)
                return results.no_screen(view)
            return results.view_answer(
                view, self.runtime.view(self.caller, name, arguments, transaction)
            )
        return None

    def _execute(self, arguments: dict[str, Any], interpreter: Interpreter) -> types.CallToolResult:
        """Run a program over the app's functions for this caller, in their own sandbox."""
        assert self.functions is not None
        code = arguments.pop(programs.CODE, None)
        read_only = arguments.pop(programs.READ_ONLY, None)
        request_id = arguments.pop(REQUEST_ID, None)
        remark = arguments.pop(REMARK, None)
        unchanged = arguments.pop(UNCHANGED, None)
        # Only a role that may change data has transactions: for any other, it isn't taken.
        transaction = arguments.pop(TRANSACTION, None) if self._transactions else None
        takes = list(self._execute_schema()["properties"])
        claims = arguments.pop(CLAIMS, None) if CLAIMS in takes else None
        if arguments:
            raise WrongArguments(unknown_text(EXECUTE, sorted(arguments), takes))
        if not isinstance(code, str) or not code.strip():
            raise WrongArguments(f"{EXECUTE} takes the program as `code`, its Python text.")
        if not isinstance(read_only, bool | None):
            raise WrongArguments("read_only must be true or false.")
        if transaction is not None and not isinstance(transaction, str):
            raise WrongArguments(_TRANSACTION_ID)
        program = Program(code, self.functions.namespaces, programs.LIMITS)
        try:
            outcome = self.runtime.execute(
                self.caller,
                program,
                interpreter,
                person=self.person,
                read_only=bool(read_only),
                request_id=request_id,
                remark=remark,
                if_unchanged_since=unchanged,
                agent=self.agent,
                transaction=transaction,
                files=self.files,
                claims=claims,
                handling=self._handling(self.person),
            )
        except Lost:
            return results.error(
                "Not done: the sandbox lost the program each time it ran, so nothing was kept. "
                "Send it again in a minute."
            )
        if isinstance(outcome, Refusal):
            return results.write_answer(outcome, has_result=False)
        claims = effects = None
        if isinstance(outcome, Committed) and isinstance(request_id, str) and self._access.claims:
            # A replayed program gives back the claims it took, live or ended.
            taken = self.runtime.claims_of_request(self.caller, request_id)
            claims = [{**claim_answer(one), "ended": one.ended} for one in taken]
        if isinstance(outcome, Committed) and isinstance(request_id, str) and self._access.effects:
            # And the effects it asked for, as they are now.
            commit = outcome.commit or ""
            effects = self.runtime.effects_of_request(self.caller, request_id, commit)
        said = programs.answer(outcome, bool(read_only), claims, effects)
        return results.program_answer(said)

    def _execute_schema(self) -> dict[str, Any]:
        """What this caller's `execute` takes: `claims` only in a role that may take one."""
        return programs.input_schema(self._access.writes, claims=bool(self._access.kinds))

    def _uploads(self, action: str, arguments: dict[str, Any]) -> dict[str, Upload]:
        """What a call of `action` takes for its file argument: the reference it was given,
        if any, but an inbox item's file, which the runtime takes itself. Raises `Refused` on a
        server that takes no file."""
        argument = self._file_arguments.get(action)
        reference = arguments.get(argument) if argument else None
        if argument is None or reference is None:
            return {}
        if not isinstance(reference, str) or not reference:
            raise WrongArguments(A_REFERENCE.format(argument=argument))
        if reference.startswith(INBOX_FILE):
            return {}
        if self.files is None:
            raise Refused(NO_FILES)
        return {argument: self.files.upload(self.caller.id, action, argument, reference)}

    def _old_data(self, name: str, error: OldData) -> str:
        """A query that failed on old data, in a call of `name`: why, with the app's error as
        this caller may read it."""
        cause = error.__cause__
        if isinstance(cause, Refused):
            # The app's own message, for a caller who may use the query.
            return f"{error} It answered: {cause.message}"
        if not isinstance(cause, Exception):
            return str(error)
        if isinstance(cause, AppError):
            # What it returned doesn't fit its annotation: the problems may quote it.
            problems = "\n".join(f"- {p.message}" for p in cause.problems)
            return self._app_failed(
                name, cause, None, f"{error} It failed:\n{problems}", f"{error} It", "."
            )
        kind, detail = described(cause)
        return self._app_failed(
            name, cause, kind, f"{error} It failed with: {detail}", f"{error} It", "."
        )


# What `screen_call` takes: the kind of call, the name of the app's action, query or view, its
# arguments, and beside them those Cliquet adds: the transaction the screen was shown in, and an
# action's request id.
_SCREEN_CALL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "kind": {"type": "string", "enum": list(SCREEN_KINDS)},
        "name": {"type": "string"},
        "arguments": {"type": "object"},
        TRANSACTION: {"type": "string"},
        REQUEST_ID: {"type": "string"},
    },
    "required": ["kind", "name"],
}

# Why a transaction's id can't be one: what gives it, as a program calls it.
_TRANSACTION_ID = (
    f"{TRANSACTION} must be the id {CLIQUET}.{tools.BEGIN_TRANSACTION}() gave, such as t-…"
)

# Why an MCP client is refused `ask_for_file` on a server with no web pages, which has no
# upload page: only the upload panel of the person's own assistant takes a file there.
NO_UPLOAD_PAGE = (
    "This server has no upload page, so no file can be asked for at this address. The person "
    "sends it from their own assistant, connected to all their apps, which shows them an "
    "upload panel and calls the action itself."
)


def _sentence(text: str) -> str:
    """A message as a sentence of its own, ending with a full stop."""
    text = text.rstrip()
    return text if text.endswith((".", "!", "?", ":")) else f"{text}."


def serve_stdio(app: AppServer) -> None:
    """Serve over stdin and stdout until the client disconnects."""

    async def run() -> None:
        stop = signal.getsignal(signal.SIGTERM)
        if callable(stop):
            # A signal always wakes the loop that handles it. Python's own handler runs between
            # two instructions: for a signal that comes just before the loop waits, that is at
            # the next message.
            loop = asyncio.get_running_loop()
            loop.add_signal_handler(signal.SIGTERM, partial(stop, signal.SIGTERM, None))
        async with stdio_server() as (read, write):
            await app.server.run(read, write, app.server.create_initialization_options())

    anyio.run(run)


def serve_http(app: AppServer, host: str, port: int) -> None:
    """Serve streamable HTTP at http://host:port/mcp until interrupted."""
    import uvicorn

    starlette = app.server.streamable_http_app(host=host)
    uvicorn.run(starlette, host=host, port=port, log_level="warning")
