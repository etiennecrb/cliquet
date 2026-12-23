"""The Webhooks tab: an app's webhooks, with how each one's last call went, and the forms that
add one, with its secret shown this once, and delete one."""

from datetime import datetime
from typing import Any

import anyio
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from cliquet_server.arguments import Refusal
from cliquet_server.db import MAX_WEBHOOKS, AppInfo, PersonInfo, WebhookInfo
from cliquet_server.endpoints import cant_start
from cliquet_server.webhook_calls import (
    CALLS_HOLD,
    SKIPPED,
    forget_webhook,
    hermes_command,
    make_webhook,
)
from cliquet_server.webhooks import Refusal as WebhookRefusal
from cliquet_server.webhooks import webhook_key

from .common import Site, form_value, manage_context, readable_time

# What the tab says after a delete: a fixed sentence for each code, so an address can't put
# words of its own on a page of Cliquet's.
_WEBHOOK_NOTICES = {
    "deleted": "Webhook deleted. Its runner is called no more.",
    "missing": "There is no such webhook.",
}


class WebhookPages:
    """The Webhooks tab and its forms, for the app's owner."""

    def __init__(self, site: Site) -> None:
        self.site = site
        self.apps = site.apps
        self.settings = site.settings
        self.auth = site.auth

    async def webhooks_tab(self, request: Request) -> Response:
        """The app's webhooks, with how each one's last call went, and the form that adds
        one. It never starts the app: an owner deletes a webhook of one that can't start."""
        found = await self.site.owner_of(request)
        if isinstance(found, Response):
            return found
        person, info = found
        notice = _WEBHOOK_NOTICES.get(request.query_params.get("notice") or "", "")
        return await self._webhooks_page(request, person, info, notice=notice)

    async def add_webhook(self, request: Request) -> Response:
        """Add a webhook, and show its secret this once. A refused one comes back as the
        owner filled it, with why."""
        found = await self.site.owned(request)
        if isinstance(found, Response):
            return found
        person, live = found
        form = await self.site.form(request)
        if isinstance(form, Response):
            return form
        role = form_value(form.get("role")) or None
        url = form_value(form.get("url"))
        roles = list(live.runtime.manifest["roles"])
        try:
            if roles and role is not None and role not in roles:
                # Only from a form older than the version live now.
                named = f"{live.info.login}/{live.info.name}"
                raise Refusal(f"{named} has no role {role} now: choose one of its roles.")
            calls = request.app.state.webhook_calls
            made = await make_webhook(self.apps, calls, live.info, role, url)
        except (ValueError, Refusal) as error:
            return await self._webhooks_page(
                request, person, live.info, notice=str(error), refused=True, role=role, url=url
            )
        hook = made.webhook
        shown = {
            "url": hook.url,
            "role": hook.role,
            "secret": made.secret,
            "command": hermes_command(made.secret),
            # Its words, each `code` part between two backticks.
            "holds": CALLS_HOLD.split("`"),
        }
        return await self._webhooks_page(request, person, live.info, made=shown)

    async def delete_webhook(self, request: Request) -> Response:
        """Delete one of the app's webhooks: its runner is called no more. It never starts the
        app, as the MCP tool doesn't."""
        found = await self.site.owner_of(request)
        if isinstance(found, Response):
            return found
        form = await self.site.form(request)
        if isinstance(form, Response):
            return form
        _person, info = found
        login, name = info.login, info.name
        calls = request.app.state.webhook_calls
        gone = await forget_webhook(self.apps, calls, login, name, request.path_params["webhook"])
        notice = "deleted" if gone else "missing"
        return RedirectResponse(f"/manage/{login}/{name}/webhooks?notice={notice}", 303)

    async def _webhooks_page(
        self,
        request: Request,
        person: PersonInfo,
        info: AppInfo,
        *,
        notice: str = "",
        refused: bool = False,
        made: dict[str, Any] | None = None,
        role: str | None = None,
        url: str = "",
    ) -> Response:
        """The Webhooks tab: 400 for a refused form, which it shows again as it was sent. It
        never starts the app: while its last start failed, or its roles aren't known without
        starting it, it lists and deletes its webhooks, and says why it adds none."""
        login, name = info.login, info.name
        hooks = await anyio.to_thread.run_sync(self.apps.database.webhooks, login, name)
        key = webhook_key(self.settings)
        cannot = key.message if isinstance(key, WebhookRefusal) else None
        # As kept at each publish and start, else from the app as it runs: never started here.
        roles = await anyio.to_thread.run_sync(self.apps.database.kept_roles, login, name)
        live = self.apps.current(login, name)
        if roles is None and live is not None:
            roles = list(live.runtime.manifest["roles"])
        failed = self.apps.failed(login, name)
        if failed is not None:
            # Its add would start it, and fail again.
            told = cant_start(failed, login, login, name, self.settings)
            cannot = cannot or told
        elif roles is None:
            # Published before its roles were kept, and not started since.
            cannot = cannot or (
                f"Cliquet doesn't know {login}/{name}'s roles yet: open the app, then come "
                "back to add a webhook."
            )
        # The header from the app as it runs, else from its record.
        context = manage_context(live or info, "webhooks")
        context["webhooks"] = {
            "csrf": self.auth.csrf_token(request) or "",
            "notice": notice[:300],
            "refused": refused,
            "made": made,
            "cannot": cannot,
            "most": MAX_WEBHOOKS,
            "roles": roles or [],
            "role": role,
            "url": url,
            "rows": [_webhook_row(hook) for hook in hooks],
        }
        page, status = "manage_webhooks.html", 400 if refused else 200
        return await self.site.console(request, person, page, context, status=status)


def _webhook_row(hook: WebhookInfo) -> dict[str, Any]:
    """One webhook, as the Webhooks tab lists it: never its secret."""
    status = hook.last_status or ""
    return {
        "id": hook.id,
        "role": hook.role,
        "url": hook.url,
        "status": status,
        # Its status says why it isn't called, and its last call went before.
        "skipped": status.startswith(SKIPPED),
        "called": _readable(hook.last_called_at),
        "failing": _readable(hook.failing_since),
    }


def _readable(at: datetime | None) -> str:
    """A time as a page shows it, or nothing."""
    return "" if at is None else readable_time(at.isoformat())
