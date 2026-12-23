"""What a person does with one of their apps through its own server: they have it described,
see its views, run programs over it, and give the files its actions take."""

from collections.abc import Callable
from functools import partial
from typing import Any, Literal
from urllib.parse import urlencode

import anyio
import mcp_types as types

from cliquet import programs, tools
from cliquet.built_ins import REFERENCE_WORKS
from cliquet.instructions import from_the_author
from cliquet.json_schema import properties_of, required_of
from cliquet.results import compact, relayed
from cliquet.tools import EXECUTE, REMARK, REQUEST_ID, SCREEN_CALL, TRANSACTION, UNCHANGED
from cliquet.words import listed
from cliquet_server.admission import app_key, own_sandbox_refusal
from cliquet_server.app_bar import BAR, app_bar
from cliquet_server.apps import Apps, AppStarting
from cliquet_server.arguments import Refusal, name_your_role, no_app, no_roles, not_held, pick_app
from cliquet_server.builder.panel import NOWHERE_TO_UPLOAD
from cliquet_server.db import PersonInfo
from cliquet_server.endpoints import (
    NoRole,
    NotStarted,
    NotYours,
    Opened,
    Registry,
    UnknownRole,
    as_owner,
)
from cliquet_server.inputs import Pending
from cliquet_server.limiter import counted, why
from cliquet_server.parts import PartRefused
from cliquet_server.sandbox_time import runs_app_code
from cliquet_server.settings import has_web_sign_in
from cliquet_server.tokens import ApiToken
from cliquet_server.tooling import ONLY_THE_PERSON, OPEN_PAGE, answer

from .names import ASK_FILE, DESCRIBE, RUN, SCREEN, SHOW


class Using:
    """Answers the person's tools that use an app, each through the app's own `AppServer`, for
    the person and a role they hold. A call it refuses raises `Refusal`."""

    def __init__(self, apps: Apps, registry: Registry, base_url: str) -> None:
        self.apps = apps
        self.registry = registry
        self.base_url = base_url
        # Whether the apps' pages are there to give, with web sign-in.
        self.pages = has_web_sign_in(apps.settings)

    async def describe_app(
        self, person: PersonInfo, app: str, role: str | None = None, agent: ApiToken | None = None
    ) -> types.CallToolResult:
        """The app's instructions, and the functions and views of the person's role."""
        opened = await self._opened(person, app, role, agent)
        # Every app's server runs programs, in their caller's own sandbox.
        functions = opened.server.functions
        assert functions is not None
        call = _fixed(opened)
        shown = [_view(tool) for tool in opened.server.views]
        data = {
            "app": opened.app,
            "role": opened.role,
            "roles": opened.held,
            "description": opened.live.info.description,
            "instructions": opened.live.instructions,
            "call": call,
            "functions": functions.text,
            "views": shown,
        }
        who = f", as {opened.role}" if opened.role is not None else ""
        instructions = from_the_author(opened.app, opened.live.instructions)
        parts = [
            f"{opened.app}{who}.",
            f"{instructions} {ONLY_THE_PERSON}",
            f"Use it with {RUN}: one short Python program over its functions, giving "
            f"{compact(call)} and the program as `code`. {programs.ABOUT}",
            functions.text,
        ]
        if shown:
            parts.append(
                f"Its views, each a screen the person sees: show one with {SHOW}, giving "
                f"{compact(call)}, the view's name as `view` and its arguments inside "
                f"`arguments`. Don't repeat what it shows.\n{compact(shown)}"
            )
        if tools.ASK_FOR_FILE in opened.tools:
            parts.append(
                f"For a file an action takes, call {ASK_FILE} itself, giving {compact(call)} and "
                "the action's name as `action`, then pass the reference it answers as the file."
            )
        return answer("\n\n".join(parts), data)

    async def show_app(
        self,
        person: PersonInfo,
        app: str,
        *,
        view: str | None = None,
        role: str | None = None,
        arguments: dict[str, Any] | None = None,
        draws_screens: bool = False,
        agent: ApiToken | None = None,
    ) -> types.CallToolResult:
        """Show one of the app's views, the role's first when none is named, as the app's page
        opens: its buttons call `SCREEN`, naming the app and the role."""
        return await self._relay(
            person,
            SHOW,
            app,
            name=view,
            role=role,
            arguments=arguments,
            draws_screens=draws_screens,
            agent=agent,
        )

    async def screen_call(
        self,
        person: PersonInfo,
        app: str,
        kind: str,
        name: str,
        *,
        role: str | None = None,
        arguments: dict[str, Any] | None = None,
        draws_screens: bool = False,
        agent: ApiToken | None = None,
        transaction: str | None = None,
        request_id: str | None = None,
    ) -> types.CallToolResult:
        """Make one call of a screen shown here, by the app's own `screen_call`: to one of its
        actions, queries or views, by its `kind`, with Cliquet's arguments beside its own, the
        `transaction` it was shown in and an action's `request_id`."""
        given = {"kind": kind, "name": name, "arguments": arguments or {}}
        added = {TRANSACTION: transaction, REQUEST_ID: request_id}
        given |= {key: value for key, value in added.items() if value is not None}
        return await self._relay(
            person,
            SCREEN,
            app,
            name=SCREEN_CALL,
            role=role,
            arguments=given,
            draws_screens=draws_screens,
            agent=agent,
        )

    async def execute(
        self,
        person: PersonInfo,
        app: str,
        code: str,
        *,
        role: str | None = None,
        read_only: bool = False,
        request_id: str | None = None,
        remark: str | None = None,
        if_unchanged_since: str | None = None,
        agent: ApiToken | None = None,
        transaction: str | None = None,
        claims: list[str] | None = None,
    ) -> types.CallToolResult:
        """Run a program over the app's functions, by the app's own `execute`."""
        given: dict[str, Any] = {programs.CODE: code, programs.READ_ONLY: read_only}
        added = {
            REQUEST_ID: request_id,
            REMARK: remark,
            UNCHANGED: if_unchanged_since,
            TRANSACTION: transaction,
            tools.CLAIMS: claims,
        }
        given |= {name: value for name, value in added.items() if value is not None}
        return await self._relay(
            person, RUN, app, name=EXECUTE, role=role, arguments=given, agent=agent
        )

    async def ask_for_app_file(
        self,
        person: PersonInfo,
        app: str,
        action: str,
        role: str | None = None,
        draws_screens: bool = False,
        agent: ApiToken | None = None,
    ) -> types.CallToolResult:
        """A reference to the file the person will upload for an action, by the app's own
        `ask_for_file`, with the panel where they upload it, or the link to its page, which a
        server with no web sign-in has none of."""
        given = {"action": action}
        result = await self._relay(
            person, ASK_FILE, app, name=tools.ASK_FOR_FILE, role=role, arguments=given, agent=agent
        )
        asked = result.structured_content
        if result.is_error or not isinstance(asked, dict):
            return result
        link = asked.get("link")
        if draws_screens:
            how = (
                "The person now sees a panel in the conversation where they choose the file and "
                "upload it. Once it is in, the panel sends you the reference, the file's name "
                "and its size, or asks the person to tell you."
            )
            if link is not None:
                how += (
                    f" If it doesn't open their file chooser, give them this link instead: {link}"
                )
        elif link is not None:
            how = f"Give the person this link, where they upload the file: {link}"
        else:
            # Nowhere to upload it: the server has no upload page, and the host no panel.
            return answer(NOWHERE_TO_UPLOAD, {"app": app, **asked})
        text = (
            f"{how}\n\nOnce the file is in, call app.{asked['action']}(...) in a program with "
            f'{RUN}, giving {asked["argument"]}="{asked["reference"]}". {REFERENCE_WORKS}'
        )
        return answer(text, {"app": app, **asked})

    async def upload_app_file(
        self,
        person: PersonInfo,
        reference: str,
        name: str,
        size: int,
        offset: int,
        data: str,
        upload: str | None = None,
    ) -> types.CallToolResult:
        """Take one part of the file the panel sends for the person's reference."""
        receive = partial(self.registry.inputs.receive_part, person.login, reference)
        try:
            got = await anyio.to_thread.run_sync(receive, name, size, offset, data, upload)
        except PartRefused as refused:
            raise Refusal(str(refused)) from None
        if not isinstance(got, Pending):
            text = f"{got.received:,} of {size:,} bytes received."
            return answer(text, {"upload": got.upload, "received": got.received, "done": False})
        text = f"{got.file_name} is uploaded for {got.action}: {got.size:,} bytes."
        data_given = {"reference": reference, "name": got.file_name, "size": got.size}
        return answer(text, {**data_given, "done": True})

    async def _relay(
        self,
        person: PersonInfo,
        how: str,
        app: str,
        *,
        name: str | None,
        role: str | None,
        arguments: dict[str, Any] | None,
        draws_screens: bool = False,
        agent: ApiToken | None = None,
    ) -> types.CallToolResult:
        """Call one of the app's tools through its own server, if `how` is the way to. A
        screen comes back with its buttons calling this endpoint's tools. A change keeps
        the name of `agent`, the API token the person connected with. No `name`, it shows the
        role's first view."""
        opened = await self._opened(person, app, role, agent)
        name = name if name is not None else _first_view(opened)
        wanted = _use(_find(opened, name))
        if wanted != how:
            raise Refusal(_WRONG_USE[wanted].format(name=name))
        given = dict(arguments or {})
        info = opened.live.info
        over = self.apps.over_budget(info.login) if runs_app_code(name) else None
        if over is not None:
            raise Refusal(over.told(person.login == info.login))
        if how == RUN:
            unready = await own_sandbox_refusal(self.apps, person.login)
            if unready is not None:
                raise Refusal(unready)
        # Counted for the app too, as on its address, so its sharers share its limit.
        key = app_key(info.login, info.name)
        with counted(self.registry.limits, key, person.login) as refusal:
            if refusal is not None:
                raise Refusal(why(refusal, opened.app))
            result = await anyio.to_thread.run_sync(
                lambda: opened.server.call(name, given, draws_screens, advice=_advice(opened)),
                limiter=self.apps.calls,
            )
        # Only a view's answer is a screen: any other is the app's own data, left as it is.
        if how == SHOW and not draws_screens and not result.is_error:
            return self._with_page(result, opened, name)
        # A screen wears the app's bar, in `_meta`, which the model never reads.
        if how == SHOW or (how == SCREEN and given["kind"] == "view"):
            bar = app_bar(
                "assistant",
                self.base_url,
                person,
                info,
                opened.server,
                opened.address,
                opened.held,
                pages=self.pages,
                owner=as_owner(agent),
            )
            return relayed(result, {}, _fixed(opened), {BAR: bar})
        return result

    def _with_page(
        self, result: types.CallToolResult, opened: Opened, view: str
    ) -> types.CallToolResult:
        """A view's answer for a host that draws no screen, with the view's page: the web page
        where the person uses it, as the role it was asked for. A server with no web sign-in
        has none: the answer stays as it is."""
        if not self.pages:
            return result
        page = f"{self.base_url}/apps/{opened.app}/{opened.address}?{urlencode({'view': view})}"
        said = f"The person uses it on its page, {page}. {OPEN_PAGE}"
        # One block, as every answer of Cliquet's: the view's words, then its page.
        if not result.content:
            return result.model_copy(
                update={"content": [types.TextContent(type="text", text=said)]}
            )
        (first, *rest) = result.content
        if isinstance(first, types.TextContent):
            first = first.model_copy(update={"text": f"{first.text}\n\n{said}"})
        else:
            rest = [first, *rest]
            first = types.TextContent(type="text", text=said)
        return result.model_copy(update={"content": [first, *rest]})

    async def _opened(
        self, person: PersonInfo, app: str, role: str | None, agent: ApiToken | None = None
    ) -> Opened:
        """The app and role a call names, among those the person may use. Anything else they
        can't open is missing, as an app that doesn't exist."""
        names = None
        if "/" not in app:
            # A name alone: whichever of the person's apps has it, if only one does, among
            # the group's for a token limited to one.
            group = None if agent is None else agent.group
            visible_apps = partial(self.apps.database.visible_apps, only_group=group)
            visible = await anyio.to_thread.run_sync(visible_apps, person.login)
            names = sorted((info.login, info.name) for info in visible if info.published_at)
        login, name = pick_app(app, names)
        app = f"{login}/{name}"
        # A role left out is the only one the person holds.
        address = None if role in (None, "") else role
        try:
            return await self.registry.open_for(
                person, login, name, address, only=True, agent=agent
            )
        except NotYours:
            raise Refusal(no_app(app)) from None
        except AppStarting as error:
            raise Refusal(f"{error}: call again in a minute.") from None
        except NotStarted as error:
            if error.retry_after is not None:
                # The month's sandbox time is used: the sentence says until when.
                raise Refusal(error.why) from None
            raise Refusal(f"{app} can't be started: {error.why}") from None
        except UnknownRole as error:
            if error.roles == []:
                raise Refusal(no_roles(app)) from None
            raise Refusal(not_held(app, error.role, error.held)) from None
        except NoRole as error:
            if error.role is None and not error.held:
                # A publish dropped the role they were given: naming one wouldn't help.
                raise Refusal(
                    f"You hold no role in {app}: ask its owner to share it again."
                ) from None
            if error.role is None:
                raise Refusal(name_your_role(app, error.held)) from None
            raise Refusal(not_held(app, error.role, error.held)) from None


# What a call through the wrong one of the person's tools answers, by the right one.
_WRONG_USE = {
    SHOW: f"{{name}} is a view: show it with {SHOW}.",
    ASK_FILE: f"{{name}} asks the person for a file: call {ASK_FILE}.",
    RUN: f"{{name}} runs a program: call {RUN}, giving the program as `code`.",
    SCREEN: "{name} is for the app's screens only: it wasn't called.",
}


def _first_view(opened: Opened) -> str:
    """The role's first view, as the app's page opens it, or the `Refusal` that says it has
    none."""
    if opened.server.views:
        return opened.server.views[0].name
    who = f" for the role {opened.role}" if opened.role is not None else ""
    raise Refusal(f"{opened.app} has no view{who}. Answer from its queries, with {RUN}.")


def _find(opened: Opened, name: str) -> types.Tool:
    """The tool of that name for the opened role. Any other says which views there are, or,
    for one of the app's functions, how a program calls it."""
    tool = opened.tools.get(name)
    if tool is not None:
        return tool
    functions = opened.server.functions
    if functions is not None and name in functions.functions:
        raise Refusal(
            f"{name} is one of the app's functions, not a view: call it as `app.{name}(...)` in "
            f"a program, with {RUN}."
        )
    built_in = name.removeprefix(tools.PREFIX)
    if functions is not None and built_in in functions.built_ins:
        raise Refusal(
            f"{name} is one of Cliquet's built-in functions, not a view: call it as "
            f"`{tools.CLIQUET}.{built_in}(...)` in a program, with {RUN}."
        )
    who = f" for the role {opened.role}" if opened.role is not None else ""
    shown = listed([one.name for one in opened.server.views]) or "none"
    raise Refusal(
        f"{opened.app} has no view {name!r}{who}. Its views are {shown}. The app may have "
        f"changed: call {DESCRIBE} again."
    )


def _use(tool: types.Tool) -> Literal["show_app", "ask_for_app_file", "execute", "screen_call"]:
    """Which of the person's tools calls this one of the app's: a view's is `SHOW`."""
    if tool.name == tools.ASK_FOR_FILE:
        return ASK_FILE
    if tool.name == EXECUTE:
        return RUN
    if tool.name == SCREEN_CALL:
        return SCREEN
    return SHOW


def _view(tool: types.Tool) -> dict[str, Any]:
    """A view's tool as `DESCRIBE` lists it: its name, its tab's wording when the app chose
    one, its description and what it takes, without the schemas' titles."""
    shown: dict[str, Any] = {"name": tool.name}
    if tool.title:
        shown["title"] = tool.title
    shown["description"] = tool.description or ""
    shown["inputSchema"] = _untitled(tool.input_schema)
    return shown


def _untitled(schema: Any) -> Any:
    """A JSON schema without the titles Pydantic gives every model and field, which only
    repeat their names. A property named title stays, and so does any value it holds."""
    if isinstance(schema, list):
        return [_untitled(one) for one in schema]
    if not isinstance(schema, dict):
        return schema
    kept: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _VALUES:
            kept[key] = value
        elif key in _BY_NAME and isinstance(value, dict):
            kept[key] = {name: _untitled(one) for name, one in value.items()}
        elif key != "title" or not isinstance(value, str):
            kept[key] = _untitled(value)
    return kept


# The keywords of a JSON schema whose value is data, not a schema, and those whose value maps
# names to schemas.
_VALUES = frozenset({"const", "default", "enum", "examples"})
_BY_NAME = frozenset({"properties", "patternProperties", "$defs", "definitions"})


def _advice(opened: Opened) -> Callable[[str, str], str]:
    """What a wrong call's answer ends with: what the tool takes, unless the answer already
    says it, and to open the app again."""

    def advice(name: str, text: str) -> str:
        schema = opened.server.takes(name)
        if schema is None:
            return f"The app may have changed: call {DESCRIBE} again."
        again = f"If that isn't what you expected, call {DESCRIBE} again: the app may have changed."
        if text.startswith(f"{name} doesn't take "):
            # The app's answer named every argument the tool takes, Cliquet's too.
            return again
        required = required_of(schema)
        parts = [
            f"{key} ({spec.get('type', 'any')}{', required' if key in required else ''})"
            for key, spec in properties_of(schema).items()
            if isinstance(spec, dict)
        ]
        return f"{name} takes {listed(parts) if parts else 'no arguments'}. {again}"

    return advice


def _fixed(opened: Opened) -> dict[str, Any]:
    """What every call of a screen shown here names, beside the call itself: the app, and the
    role it was shown as."""
    fixed: dict[str, Any] = {"app": opened.app}
    if opened.role is not None:
        fixed["role"] = opened.role
    return fixed
