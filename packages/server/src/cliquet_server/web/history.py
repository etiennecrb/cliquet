"""The History tab, the page of one change, and the forms that restore an earlier version and
undo a change: for the app's owner only. `changes` reads what they show."""

from typing import Any

import anyio
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from cliquet.roles import NoSuchRole, access
from cliquet.tools import REVERT
from cliquet_server.admission import app_key
from cliquet_server.apps import Apps, AppStarting, Live, UnknownApp
from cliquet_server.builder import Builder, BuilderError
from cliquet_server.db import PersonInfo
from cliquet_server.diffs import change_entry
from cliquet_server.endpoints import Registry
from cliquet_server.executor import SandboxError
from cliquet_server.pages import problem
from cliquet_server.repos import is_publish
from cliquet_server.roles import NO_ROLE

from .changes import change_page, latest_changes, versions
from .common import Site, manage_context, no_such_app, refusal_text

# What the tab says after a form: a fixed sentence for each code, so an address can't put words
# of its own on a page of Cliquet's.
_HISTORY_NOTICES = {
    "restored": "The version you chose is live again.",
    "undone": "Undone. The undo is the newest change, and can be undone in turn.",
    "undone-freed": "Undone. The undo is the newest change. It freed the change's effects, so it "
    "can't be undone itself: ask for them again instead.",
    "already-undone": "Nothing changed: what that change did is undone already.",
}


class HistoryPages:
    """The History tab, the page of each change, and their forms, for the app's owner."""

    def __init__(self, site: Site, builder_core: Builder | None, registry: Registry) -> None:
        self.site = site
        self.apps = site.apps
        # The builder's drafts, through which a version is restored.
        self.builder_core = builder_core
        # The apps' MCP servers, through which the owner undoes a change as `cliquet.revert` does.
        self.registry = registry

    async def history(self, request: Request) -> Response:
        """The app's latest changes."""
        found = await self.site.owned(request)
        if isinstance(found, Response):
            return found
        person, live = found
        notice = _HISTORY_NOTICES.get(request.query_params.get("notice", ""), "")
        return await self._history_page(request, person, live, notice)

    async def _history_page(
        self, request: Request, person: PersonInfo, live: Live, notice: str, failed: bool = False
    ) -> Response:
        """The History tab, with what the last restore said, if anything."""
        context = await anyio.to_thread.run_sync(_history, self.apps, live, person)
        context.update(
            {"can_restore": self.builder_core is not None, "notice": notice, "failed": failed}
        )
        page, status = "manage_history.html", 409 if failed else 200
        return await self.site.console(request, person, page, context, status=status)

    async def restore(self, request: Request) -> Response:
        """Restore an earlier version and publish it, with every check publish runs: for the
        owner only."""
        found = await self.site.owned(request)
        if isinstance(found, Response):
            return found
        person, live = found
        form = await self.site.form(request)
        if isinstance(form, Response):
            return form
        login, name = live.info.login, live.info.name
        if self.builder_core is None:
            return no_such_app(request, login, name)
        # A restore publishes: it builds and tests in the sandbox, as a builder's tool does.
        over = self.apps.over_budget(login)
        if over is not None:
            message = f"Not restored: {over}"
            return await self._history_page(request, person, live, message, failed=True)
        repo = self.apps.repo(login, name)
        before = await anyio.to_thread.run_sync(repo.published)
        done = RedirectResponse(f"/manage/{login}/{name}/history?notice=restored", 303)
        try:
            answer = await anyio.to_thread.run_sync(
                self.builder_core.restore_and_publish, login, name, request.path_params["commit"]
            )
        except (BuilderError, AppStarting, SandboxError, UnknownApp) as error:
            # A version that went live, then failed to start again, is restored all the same.
            if await anyio.to_thread.run_sync(repo.published) != before:
                return done
            if isinstance(error, BuilderError):
                message = f"Not restored: {error}"
            else:
                message = "Not restored: the app or its sandbox can't be reached now. Try again."
        else:
            if answer["published"]:
                return done
            message = "Not restored: " + " ".join(
                f"{check['check']}: no. {check['detail']}"
                for check in answer["checks"]
                if not check["ok"]
            )
        # The version that is live, which the restore didn't replace.
        return await self._history_page(request, person, live, message, failed=True)

    async def change(self, request: Request) -> Response:
        """One change of the app's history, with its diff: for the owner only."""
        found = await self.site.owned(request)
        if isinstance(found, Response):
            return found
        person, live = found
        return await self._change_page(request, person, live, "")

    async def _change_page(
        self, request: Request, person: PersonInfo, live: Live, notice: str, failed: bool = False
    ) -> Response:
        """The page of one change, with what the last undo said, if anything."""
        # Git is read in a thread, off the event loop.
        shown = await anyio.to_thread.run_sync(change_page, live, request.path_params["commit"])
        if shown is None:
            app = f"{live.info.login}/{live.info.name}"
            return problem(request, 404, "No such change", f"There is no such change in {app}.")
        context = manage_context(live, "history")
        context.update(shown)
        context.update({"notice": notice[:300], "failed": failed})
        page, status = "manage_change.html", 409 if failed else 200
        return await self.site.console(request, person, page, context, status=status)

    async def undo(self, request: Request) -> Response:
        """Undo one change, as `cliquet.revert` does in a program: through the app's rules,
        kept as a new change. For the owner only, and never a publish, which a restore undoes."""
        found = await self.site.owned(request)
        if isinstance(found, Response):
            return found
        person, live = found
        form = await self.site.form(request)
        if isinstance(form, Response):
            return form
        login, name = live.info.login, live.info.name
        commit = request.path_params["commit"]
        entry = await anyio.to_thread.run_sync(change_entry, live.runtime.store, commit)
        if entry is None:
            why = f"There is no such change in {login}/{name}."
            return problem(request, 404, "No such change", why)
        if is_publish(entry):
            message = "A publish isn't undone here: restore an earlier version from History."
            return await self._change_page(request, person, live, message, failed=True)
        role = _undoing_role(live.runtime.manifest, entry.action or "")
        try:
            server = await self.registry.app_server(login, name, role, person.login)
        except AppStarting, NoSuchRole, SandboxError, UnknownApp:
            # Or a publish just dropped this role: trying again finds one of the new version.
            message = "Not undone: the app can't be reached now. Try again."
            return await self._change_page(request, person, live, message, failed=True)
        # Counted as a call of the app's screens, as the owner's other calls from a page are.
        key, who = app_key(login, name), person.login
        with self.site.screen_call(key, f"{login}/{name}", who, login) as over:
            if over is not None:
                message = f"Not undone: {refusal_text(over)}"
                return await self._change_page(request, person, live, message, failed=True)
            answer = await anyio.to_thread.run_sync(
                server.call_built_in, REVERT, {"commit": commit}, limiter=server.limiter
            )
        if answer.is_error:
            said = " ".join(part.text for part in answer.content if part.type == "text")
            return await self._change_page(request, person, live, said, failed=True)
        made = (answer.structured_content or {}).get("commit")
        notice = "already-undone"
        if made:
            undo = await anyio.to_thread.run_sync(change_entry, live.runtime.store, made)
            notice = "undone-freed" if undo is not None and undo.freed else "undone"
        return RedirectResponse(f"/manage/{login}/{name}/history?notice={notice}", 303)


def _history(apps: Apps, live: Live, person: PersonInfo) -> dict[str, Any]:
    """The history page's context: the latest changes and publishes, read from git."""
    context = manage_context(live, "history")
    context["entries"] = latest_changes(live, person, 50)
    context["versions"] = versions(apps.repo(live.info.login, live.info.name), 20)
    return context


def _undoing_role(manifest: dict[str, Any], action: str) -> str:
    """The role the owner undoes a change of `action` as: the first of the app's roles that
    may call it, or that may call an action at all for an undo's own change. The owner holds
    every role. `-` for an app without roles."""
    roles = list(manifest["roles"])
    may = [access(manifest, role).actions for role in roles]
    found = next(
        (role for role, actions in zip(roles, may, strict=True) if action in actions), None
    )
    found = found or next((role for role, actions in zip(roles, may, strict=True) if actions), None)
    return found or (roles[0] if roles else NO_ROLE)
