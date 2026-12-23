"""What the builder's tools do, thin over `Builder`, which `add_builder` publishes, and
`owned_app`, which finds the app of the caller's that a tool changes."""

import json
from functools import partial
from typing import Any

import anyio
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from fastmcp.utilities.types import Image
from mcp_types import CallToolResult, TextContent

from cliquet.execution import Interpreter
from cliquet_server.apps import Apps
from cliquet_server.callers import caller, draws_screens, token_group
from cliquet_server.limiter import Limits
from cliquet_server.programs import CallerSandbox
from cliquet_server.tooling import OPEN_PAGE, answer

from .core import Builder
from .errors import made_elsewhere
from .panel import NOWHERE_TO_UPLOAD
from .programs import answer_texts, build
from .steps import admit, admit_try
from .trying import ENDED


class BuilderTools:
    """What each of the builder's tools does for the person who calls it. With `limits`, each
    step that runs in the owner's sandbox counts against their runs per hour. `build_app` runs
    its programs with `interpreter`, by default in the owner's sandbox, counted as its time."""

    def __init__(
        self,
        apps: Apps,
        builder: Builder,
        limits: Limits | None = None,
        interpreter: Interpreter | None = None,
    ) -> None:
        self.apps, self.builder, self.limits = apps, builder, limits
        self.interpreter = interpreter or CallerSandbox(apps)
        # Whether the drafts and apps have web pages to link to: only with web sign-in.
        self.pages = builder.workshop.pages

    async def _run(self, action: Any, *args: Any, **kwargs: Any) -> Any:
        """Run a `Builder` method in one of the builder's own worker threads."""
        call = partial(action, *args, **kwargs)
        return await anyio.to_thread.run_sync(call, limiter=self.apps.builder_calls)

    async def ask_for_data_file(self, app: str, path: str) -> CallToolResult:
        """Where the person uploads the file: the panel, or the draft's page, when they have
        either."""
        asked = await self._run(self.builder.ask_for_file, *await owned_app(self.apps, app), path)
        if draws_screens():
            how = (
                "The person now sees a panel in the conversation where they choose the file and "
                "upload it. Once it is in, the panel sends you its path and size, or asks the "
                "person to tell you."
            )
            if "link" in asked:
                how += " If it doesn't open their file chooser, give them the link instead."
            asked["next"] = f"{how} {asked['next']}"
        elif "link" in asked:
            asked["next"] = f"Give the person this link. {asked['next']}"
        else:
            # Nowhere to upload it: the server has no upload page, and the host no panel.
            asked["next"] = NOWHERE_TO_UPLOAD
        return answer(json.dumps(asked, indent=2), asked)

    async def upload_file(
        self, app: str, path: str, *, size: int, offset: int, data: str, upload: str | None
    ) -> CallToolResult:
        """Take one part of a file from the panel: `size` is the whole file's, in bytes, `offset`
        where this part starts, `data` the part in base64, and `upload` the id the first part's
        answer gave. The last part puts the file in the draft."""
        login, app = await owned_app(self.apps, app)
        # The file passes through the host, never through the model: a client that draws no
        # panel may still list the tool to its model, which would retype the person's data.
        if not draws_screens():
            instead = (
                " Give the person the link from ask_for_data_file instead." if self.pages else ""
            )
            raise ToolError(f"upload_file is for the panel ask_for_data_file shows.{instead}")
        taken = await self._run(
            self.builder.upload_file, login, app, path, size, offset, data, upload
        )
        if taken["done"]:
            text = f"{path} is in the draft: {size:,} bytes."
        else:
            text = f"{taken['received']:,} of {size:,} bytes received."
        return answer(text, taken)

    async def delete_app(self, app: str, confirm: str) -> dict[str, Any]:
        """Delete the app, as `Builder.delete_app` does."""
        login, name = await owned_app(self.apps, app)
        return await self._run(self.builder.delete_app, login, name, confirm)

    async def docs(self, topic: str | None, part: str | None, search: str | None) -> str:
        """The builder's guides, as `Builder.docs` gives them."""
        return await self._run(self.builder.docs, topic, part, search)

    async def build_app(
        self,
        app: str,
        *,
        code: str | None,
        files: dict[str, str] | None,
        edits: list[dict[str, Any]] | None,
        role: str | None,
    ) -> ToolResult:
        """Write the files and the edits, then run the program, and answer with its last line,
        what it printed and its pictures."""
        login, name = await owned_app(self.apps, app, creates=True)
        # A token limited to a group starts its new apps for the group.
        given = (code, files, edits or [], role, token_group())
        built = await self._run(
            build, self.builder, self.interpreter, self.limits, login, name, *given
        )
        content: list[TextContent | Image] = [_text(text) for text in answer_texts(built)]
        for line, png in built.pictures:
            content += [_text(line), Image(data=png, format="png")]
        return ToolResult(content=content, is_error=built.stopped is not None)

    async def preview_app(
        self,
        app: str,
        *,
        view: str | None,
        role: str | None,
        arguments: dict[str, Any] | None,
    ) -> CallToolResult:
        """Show a draft's view on its preview, or give the preview's page to a host that draws
        no views."""
        login, app = await owned_app(self.apps, app)
        # Showing a view starts the preview when none runs: a run of its own.
        admit_try(self.builder, self.limits, login, app)
        shown, notice = await self._run(
            self.builder.show_preview, login, app, view, role, arguments
        )
        if not draws_screens():
            text = (
                "This assistant can't draw views. Look at the view yourself with "
                "builder.screenshot, and click through it with builder.click."
            )
            if self.pages:
                link = self.builder.workshop.build_url(app, "preview")
                text += f" The person uses the preview on its page, {link}. {OPEN_PAGE}"
            return answer(_noticed(text, notice))
        text = (
            f"The person now sees the view {shown['view']} of the draft, on the preview. They "
            "can click through it: what they change is kept in the preview, not in the live app. "
            "Don't repeat what it shows."
        )
        return answer(_noticed(text, notice), shown)

    async def preview_call(
        self,
        preview: str,
        tool: str,
        *,
        arguments: dict[str, Any] | None,
        role: str | None,
        app_py: str,
        request_id: str | None,
    ) -> ToolResult:
        """Make one call of a view, on the preview it was shown on, as the role it was shown as:
        `tool` is the app tool it calls, or the view it lays out again."""
        login, group = caller(self.apps).login, token_group()
        if group is not None:
            # As every builder's tool, only on an app a token limited to a group may build.
            session = self.builder.previews.get(preview)
            if session is not None and not await _builds_for_group(
                self.apps, login, session.app, group
            ):
                raise ToolError(ENDED)
        # A screen's call into the sandbox is never a run of its own.
        admit(self.apps, self.limits, login, runs=False)
        result = await self._run(
            self.builder.preview_call, login, preview, app_py, tool, arguments, role, request_id
        )
        text = "\n".join(part.text for part in result.content if isinstance(part, TextContent))
        if result.is_error:
            raise ToolError(text)
        return ToolResult(
            content=list(result.content), structured_content=result.structured_content
        )


async def owned_app(apps: Apps, app: str, *, creates: bool = False) -> tuple[str, str]:
    """The caller's login and the name of their app, named alone or as their own owner/name:
    an app of anyone else's is refused. A token limited to a group changes only the apps it
    started for the group: one of theirs the group has, made elsewhere, is refused as one it
    only uses, and any other in the same words as a missing one, so its name stays private,
    unless the tool `creates` one: a new name then goes on, for builder.create() to start an
    app for the group, and a taken one can't be used. Every builder's tool finds its app
    here."""
    mine = caller(apps).login
    owner, slash, name = app.strip().rpartition("/")
    if slash and owner != mine:
        raise ToolError(
            f"Only {owner} builds {app}. Name one of your own apps, alone or as "
            f"{mine}/<name>: list_apps lists them."
        )
    group = token_group()
    if group is None:
        return mine, name
    database = apps.database

    def refusal() -> str | None:
        if database.app(mine, name) is None:
            return None if creates else _no_group_app(name, group)
        if any(one.name == name for one in database.built_for_group(mine, group)):
            return None
        found = database.group(group)
        shares = () if found is None else found.shares
        if any((one.login, one.name) == (mine, name) for one in shares):
            return made_elsewhere(f"{mine}/{name}", group)
        if creates:
            return (
                f"The name {name} can't be used for an app of the group {group}. Call "
                "list_apps to see the group's apps, or choose another name."
            )
        return _no_group_app(name, group)

    refused = await anyio.to_thread.run_sync(refusal)
    if refused is not None:
        raise ToolError(refused)
    return mine, name


def _no_group_app(name: str, group: str) -> str:
    """Why a token limited to the group finds no app of its person's to change: none by that
    name, or one it may not even name."""
    return (
        f"You have no app named {name} for the group {group}. Call list_apps to see the "
        "group's apps, or start one for it with build_app and builder.create()."
    )


async def _builds_for_group(apps: Apps, login: str, name: str, group: str) -> bool:
    """Whether a token of `login`'s limited to the group may build their app `name`: one it
    started for the group, or none yet, which it may start."""
    database = apps.database

    def builds() -> bool:
        if database.app(login, name) is None:
            return True
        return any(one.name == name for one in database.built_for_group(login, group))

    return await anyio.to_thread.run_sync(builds)


def _noticed(text: str, notice: str | None) -> str:
    """A preview tool's text, then what to say about the preview, if anything."""
    return text if notice is None else f"{text}\n\n{notice}"


def _text(text: str) -> TextContent:
    """A block of a tool's content for one text: FastMCP sends a list of plain strings as one
    JSON text, `["..."]`, which a model reads as code."""
    return TextContent(type="text", text=text)
