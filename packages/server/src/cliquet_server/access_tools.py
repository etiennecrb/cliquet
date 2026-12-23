"""The tools on the person's endpoint that hand out and take back access to the person's apps,
served to the people who may build, with the builder's: share an app with an email or a group
and revoke a share, as the console's Sharing tab does, create, list and revoke API tokens, and
create, list and delete an app's webhooks, its owner's alone.

Only the person decides who gets in: `tooling.ONLY_THE_PERSON` says so in the endpoint's
instructions, and `tooling.WHEN_ASKED` in each tool that hands out or takes back access. A
token limited to a group shares and revokes only the apps it started for the group, as
`owned_app` finds them, and only with its own group, as `_audience` decides. A
token made here is always limited to apps or to a group, and its secret reaches the model only
when the caller is itself a token for everywhere, which makes it: a person who signed in makes
it themselves, in the token panel or on the API tokens page, so the secret passes through their
browser alone.

A webhook's secret is shown once, in the answer that makes it, for the person to give to the
runner: Cliquet keeps none, and derives it from its own secret key each time it calls.
"""

from collections.abc import Callable
from datetime import datetime
from functools import partial
from typing import Annotated, Any

import anyio
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp_types import CallToolResult
from pydantic import BaseModel, ConfigDict, Field

from cliquet import views
from cliquet.mcp_server import compact
from cliquet.tools import listed
from cliquet_server import person_tokens, sharing, webhooks
from cliquet_server import tokens as api_tokens
from cliquet_server.addresses import filled_tokens_link, me_address
from cliquet_server.apps import Apps
from cliquet_server.arguments import App, Refusal, Role, either_group, group_name
from cliquet_server.builder.errors import no_such_app
from cliquet_server.builder.panel import token_panel_html, token_panel_uri
from cliquet_server.builder.server import builder_tool, owned_app
from cliquet_server.callers import api_token, caller, draws_screens, token_group
from cliquet_server.db import AppInfo, HeldRole, PersonInfo, TokenInfo, TokenLimit
from cliquet_server.roles import NO_ROLE, role_label
from cliquet_server.settings import has_web_sign_in
from cliquet_server.token_words import token_giver
from cliquet_server.tooling import DESTROYS, READS, WHEN_ASKED, WRITES, answer, idempotent
from cliquet_server.webhook_calls import WebhookCalls, forget_webhook, how_to_give, make_webhook

SHARE_APP, REVOKE_SHARE = "share_app", "revoke_share"
CREATE_TOKEN, LIST_TOKENS, REVOKE_TOKEN = "create_token", "list_tokens", "revoke_token"
CREATE_WEBHOOK, LIST_WEBHOOKS = "create_webhook", "list_webhooks"
DELETE_WEBHOOK = "delete_webhook"
# The tool only the token panel calls, for the person's click on Create.
ISSUE_TOKEN = "issue_token"

# Why `create_token` makes no token for everywhere: decision 3 of the issue, as the rules say.
_LIMITED = (
    "A token made here is limited to apps, one role in each, or to a group: name at least one "
    "app in apps, or the group."
)
NOT_EVERYWHERE = (
    f"{_LIMITED} A token for everywhere is made by the person on the console's API tokens page."
)
# Why it makes none that never expires, which an agent would forget.
_LIFETIME = (
    f"A token made here works for {api_tokens.lifetimes()}, {api_tokens.DEFAULT_DAYS} by "
    "default: choose one in days."
)
NOT_FOR_GOOD = (
    f"{_LIFETIME} A token that never expires is made by the person on the console's API tokens "
    "page."
)


def _not_made_here(giver: str | None) -> tuple[str, str]:
    """`NOT_EVERYWHERE` and `NOT_FOR_GOOD`, or, on a server with no web sign-in, the same
    refusals that send the person to `giver`, as `token_giver` names them."""
    if giver is None:
        return NOT_EVERYWHERE, NOT_FOR_GOOD
    return (
        f"{_LIMITED} A token for everywhere comes from {giver}.",
        f"{_LIFETIME} A token that never expires comes from {giver}.",
    )


# One app a token works for, as one of the person's roles in it. No docstring: it would be
# the schema's description, which every conversation carries.
class TokenApp(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app: App
    role: Role = None


_NAME = Annotated[
    str,
    Field(
        description=f'Such as "Till import", at most {api_tokens.MAX_NAME} characters: the '
        "history keeps it with each change."
    ),
]
_DAYS = Annotated[
    int | None,
    Field(
        description=f"{api_tokens.lifetimes()}. Leave it out for {api_tokens.DEFAULT_DAYS}.",
    ),
]


def _lifetime(days: int | None, not_for_good: str = NOT_FOR_GOOD) -> None:
    """Refuse a lifetime a token made here can't have: 0, for one that never expires, with
    who makes that, as `not_for_good` says, and any other with the lifetimes it may have.
    None is the default."""
    if days == 0:
        raise ToolError(not_for_good)
    if days is not None and days not in api_tokens.LIFETIMES:
        raise ToolError(
            f"A token made here works for {api_tokens.lifetimes()}: choose one in days."
        )


class AccessTools:
    """What each of these tools does for the person who calls it: `add_access_tools` publishes
    them. The shared checks' refusals, a `ValueError`'s or a `Refusal`'s sentence, get out as
    they are, for the tool to answer. `calls`, the server's webhooks' calls, checks a webhook's
    address and is told of each one made or deleted."""

    def __init__(self, apps: Apps, calls: WebhookCalls | None = None) -> None:
        self.apps, self.calls = apps, calls
        self.base_url = apps.settings.base_url
        self._not_everywhere, self._not_for_good = _not_made_here(token_giver(apps.settings))
        # What a host that draws no panel does instead: a server with no web sign-in has no page
        # to link to, and every caller there holds a token, which makes the token itself.
        self._no_panel = (
            f"Give the person the link from {CREATE_TOKEN} instead."
            if has_web_sign_in(apps.settings)
            else f"With a token, {CREATE_TOKEN} makes the token itself."
        )

    async def _owned(self, app: str) -> AppInfo:
        """The caller's own app, named alone or as their owner/name."""
        login, name = await owned_app(self.apps, app)
        info = await anyio.to_thread.run_sync(self.apps.database.app, login, name)
        if info is None:
            raise ToolError(no_such_app(name))
        return info

    async def _limits(
        self, person: PersonInfo, wanted: list[TokenApp] | None, group: str | None
    ) -> tuple[list[TokenLimit] | None, str | None]:
        """The limits `wanted` names, one at least, each a role the person holds, or instead
        the group, in lower case, with None for limits."""
        group = group_name(group)
        if group is not None:
            if wanted:
                raise ToolError(
                    "A token is limited to apps or to a group, never both: choose one of them."
                )
            return None, group
        if not wanted:
            raise ToolError(self._not_everywhere)
        # Only the apps the token names: an owner's whose roles aren't kept yet starts.
        found = await person_tokens.named_places(self.apps, person, [one.app for one in wanted])
        limits = [
            person_tokens.limit_for(place, one.role)
            for place, one in zip(found, wanted, strict=True)
        ]
        return limits, None

    async def share_app(
        self, app: str, *, role: str | None, email: str | None, group: str | None
    ) -> CallToolResult:
        """Share the caller's app with an email or a group, as the console's Sharing form does,
        and say so in its words."""
        info = await self._owned(app)
        named = f"{info.login}/{info.name}"
        group = _audience("email", email, group, _not_a_member)
        if group is not None:
            text = await sharing.share_with_group(self.apps, info, group, role)
            return answer(text, {"app": named, "group": group, "done": "shared"})
        assert email is not None
        done, text = await sharing.share(self.apps, info, email, role)
        return answer(text, {"app": named, "email": email, "done": done})

    async def revoke_share(
        self, app: str, *, who: str | None, role: str | None, group: str | None
    ) -> CallToolResult:
        """Take the caller's app back from a member or a group, or cancel a share not yet accepted,
        in words that never say whether an email has an account."""
        info = await self._owned(app)
        named = f"{info.login}/{info.name}"
        held = f" as {role}" if role is not None else ""
        group = _audience("who", who, group, lambda one: _not_shared(named, one, held))
        if group is not None:
            unshare = partial(self.apps.database.unshare_from_group, info.login, info.name)
            taken = await anyio.to_thread.run_sync(unshare, group, role)
            if not taken:
                raise ToolError(_not_shared(named, group, held))
            roles = [role_label(one) for one in taken]
            text = (
                f"The group {group} no longer holds {named} as {listed(roles)}: its members lose "
                "it from now on, unless they hold it otherwise."
            )
            return answer(text, {"app": named, "group": group, "roles": roles})
        assert who is not None
        gone = await anyio.to_thread.run_sync(sharing.revoke, self.apps.database, info, who, role)
        # A group may give them the app too: a share of their own taken back leaves that.
        through = partial(sharing.through_groups, self.apps.database, info, who, role)
        still = await anyio.to_thread.run_sync(through)
        given = who.strip()
        if not gone and still:
            raise ToolError(
                f"{given.lower()} holds {named} {_through(still)}, not by a share of their own: "
                "nothing was taken back. Give group to take it back from the whole group."
            )
        if not gone:
            raise ToolError(
                f"Nothing of {named} is held by {given}{held}, or waits for them: "
                "builder.overview() in build_app lists its members and the shares not yet "
                "accepted."
            )
        roles = [role_label(one) for one in gone]
        if "@" in given:
            text = f"The share of {named} with {given} as {listed(roles)} is cancelled."
        else:
            # The login as it is kept.
            given = given.lower()
            text = f"{given} no longer holds {named} as {listed(roles)}, from now on."
            if still:
                text = (
                    f"{given} no longer holds {named} as {listed(roles)} by a share of their own, "
                    f"but still holds it {_through(still)}."
                )
        return answer(text, {"app": named, "who": given, "roles": roles})

    async def create_token(
        self, name: str, *, apps: list[TokenApp] | None, days: int | None, group: str | None
    ) -> CallToolResult:
        """Make a token when a token for everywhere asks. With a sign-in, the person makes it: say
        where, in the panel or on the API tokens page."""
        _lifetime(days, self._not_for_good)
        person = caller(self.apps)
        limits, group = await self._limits(person, apps, group)
        maker = api_token()
        if maker is not None:
            # Without days, it ends with its maker if that one ends sooner than the default.
            info, secret = await person_tokens.create_token(
                self.apps, person, name, limits, made_by=maker.id, days=days, group=group
            )
            where = person_tokens.where(self.base_url, info.limits, info.group)
            return _made(info, secret, where, self.base_url)
        # A sign-in: the person makes it themselves, and the secret never reaches the model.
        days = days or api_tokens.DEFAULT_DAYS
        name = await person_tokens.check_token(self.apps, person, name, limits or (), group=group)
        where = person_tokens.where(self.base_url, None if limits is None else tuple(limits), group)
        link = f"{self.base_url}{filled_tokens_link(name, limits or (), days, group=group)}"
        works = f"{where['label']}, for {days} days"
        if draws_screens():
            text = (
                f"The person now sees a panel in the conversation to create the token {name}. "
                f"{works}. They click Create there and see its secret there: you never "
                "do. Once it is made, the panel gives you its token_id, or the person tells you. "
                f"If the panel doesn't show, give them this link instead: {link}"
            )
            asked = [_asked(one) for one in limits or ()]
            data = {"name": name, "apps": asked, "days": days, "where": where, "link": link}
            if group is not None:
                data["group"] = group
            return answer(text, data)
        text = (
            f"The person makes the token {name} themselves, so its secret never reaches you: "
            f"give them this link to the API tokens page, with its form filled in: {link} "
            f"{works}. They click Make a token there, and copy its secret into the "
            f"agent's settings. Then {LIST_TOKENS} shows it."
        )
        return answer(text, {"name": name, "days": days, "where": where, "link": link})

    async def issue_token(
        self, name: str, *, apps: list[TokenApp] | None, days: int, group: str | None
    ) -> CallToolResult:
        """Make the token the person asked for in the panel `create_token` shows, for the panel
        alone."""
        # The secret passes through the host to the panel, never through the model: a client
        # that draws no panel may still list the tool to its model.
        if not draws_screens():
            raise ToolError(
                f"{ISSUE_TOKEN} is for the panel {CREATE_TOKEN} shows. {self._no_panel}"
            )
        if api_token() is not None:
            raise ToolError(
                f"{ISSUE_TOKEN} is for a person who signed in: with a token, {CREATE_TOKEN} "
                "makes the token itself."
            )
        # Checked again, as the person created it in the panel.
        _lifetime(days)
        person = caller(self.apps)
        limits, group = await self._limits(person, apps, group)
        info, secret = await person_tokens.create_token(
            self.apps, person, name, limits, days=days, group=group
        )
        # The panel shows the secret from the data: the text, which a host may show its model,
        # holds none.
        where = person_tokens.where(self.base_url, info.limits, info.group)
        text = f"Made the token {info.name}, {info.public_id}. The panel shows its secret, once."
        return answer(text, _made_data(info, secret, where))

    async def list_tokens(self) -> CallToolResult:
        """The caller's tokens, newest first, the one the call is made with marked `current`."""
        person = caller(self.apps)
        tokens = await anyio.to_thread.run_sync(self.apps.database.tokens, person.id)
        current = api_token()
        now = self.apps.now()
        rows = [
            {
                "token_id": one.public_id,
                "name": one.name,
                "where": person_tokens.where(self.base_url, one.limits, one.group),
                "group": one.group,
                "created_at": one.created_at.isoformat(),
                "last_used_at": _iso(one.last_used_at),
                "expires_at": _iso(one.expires_at),
                "expired": one.expired(now),
                "made_by": one.made_by,
                "current": current is not None and current.id == one.public_id,
            }
            for one in tokens
        ]
        data = {"tokens": rows}
        if not rows:
            return answer(f"The person has no API token. {CREATE_TOKEN} makes one.", data)
        text = (
            "The person's API tokens, newest first. `current` marks the one you call with, "
            f"`made_by` the token that made one, which takes it along when it is revoked, and "
            "`expires_at` null one that never expires. An expired one works nowhere, and keeps "
            "its name until it is revoked:\n"
            f"{compact(data)}"
        )
        return answer(text, data)

    async def revoke_token(self, token_id: str) -> CallToolResult:
        """Revoke one of the caller's tokens, by its id, and the tokens it made."""
        person = caller(self.apps)
        given = token_id.strip()
        if api_tokens.is_token(given):
            # A secret, pasted by mistake: never repeated, not even in a refusal.
            raise ToolError(
                f"That is a token's secret, not its id: pass its tok_ id, from {LIST_TOKENS}. "
                "A secret pasted in a conversation is no longer secret: revoke that token."
            )
        database = self.apps.database
        found = await anyio.to_thread.run_sync(database.find_token, person.id, given)
        went = None
        if found is not None:
            went = await anyio.to_thread.run_sync(database.revoke_token, person.id, found[0])
        if found is None or went is None:
            raise ToolError(
                f"The person has no token with the id {given!r}: call {LIST_TOKENS} for their "
                "tokens' ids."
            )
        name = found[1]
        text = f"Revoked {name}: it works nowhere any more."
        if went:
            text += f" The tokens it made went with it: {', '.join(went)}."
        current = api_token()
        if current is not None and current.id == given:
            text += " It is the token you call with: your next call with it is refused."
        return answer(text, {"token_id": given, "name": name, "went_with_it": went})

    async def create_webhook(self, app: str, *, url: str, role: str | None) -> CallToolResult:
        """Make a webhook of the caller's app, and give its secret, this once."""
        info = await self._owned(app)
        maker = api_token()
        made = await make_webhook(
            self.apps, self.calls, info, role, url, made_by=None if maker is None else maker.name
        )
        hook, secret = made.webhook, made.secret
        named = f"{info.login}/{info.name}"
        whose = "" if hook.role is None else f" for {hook.role}"
        text = (
            f"Made the webhook {hook.id}: {named} calls {hook.url} when it has work{whose}. "
            f"This is the only time its secret is shown: {secret}\n\n{how_to_give(secret)}"
        )
        data = {
            "webhook_id": hook.id,
            "app": named,
            "role": hook.role,
            "url": hook.url,
            "secret": secret,
        }
        return answer(text, data)

    async def list_webhooks(self, app: str) -> CallToolResult:
        """The webhooks of the caller's app, oldest first, with how each one's last call went."""
        info = await self._owned(app)
        named = f"{info.login}/{info.name}"
        found = await anyio.to_thread.run_sync(self.apps.database.webhooks, info.login, info.name)
        rows = [
            {
                "webhook_id": one.id,
                "role": one.role,
                "url": one.url,
                "made_by": one.made_by,
                "created_at": one.created_at.isoformat(),
                "last_called_at": _iso(one.last_called_at),
                "last_status": one.last_status,
                "failing_since": _iso(one.failing_since),
            }
            for one in found
        ]
        data = {"app": named, "webhooks": rows}
        if not rows:
            return answer(f"{named} has no webhook. {CREATE_WEBHOOK} makes one.", data)
        text = (
            f"The webhooks of {named}, oldest first. `last_status` is how its last call went, "
            "such as 200 or timeout, or why it isn't called, as `skipped: …`, and "
            "`failing_since` null while its calls go through. "
            f"A secret is shown only when its webhook is made:\n{compact(data)}"
        )
        return answer(text, data)

    async def delete_webhook(self, app: str, webhook_id: str) -> CallToolResult:
        """Delete one of the webhooks of the caller's app, by its id."""
        info = await self._owned(app)
        named = f"{info.login}/{info.name}"
        given = webhook_id.strip()
        if given.startswith(webhooks.SECRET_PREFIX):
            # A secret, pasted by mistake: never repeated, not even in a refusal.
            raise ToolError(
                f"That is a webhook's secret, not its id: pass its wh_ id, from {LIST_WEBHOOKS}."
            )
        gone = await forget_webhook(self.apps, self.calls, info.login, info.name, given)
        if not gone:
            raise ToolError(
                f"{named} has no webhook with the id {given!r}: call {LIST_WEBHOOKS} for its "
                "webhooks' ids."
            )
        text = f"Deleted the webhook {given}: its runner is called no more about {named}."
        return answer(text, {"app": named, "webhook_id": given})


def add_access_tools(
    mcp: FastMCP, served: Apps, calls: WebhookCalls | None = None
) -> frozenset[str]:
    """Add the tools that hand out and take back access to `mcp`, and give their names, for
    `BuildersOnly` to keep them to the people who may build. The shared checks' refusals, a
    `ValueError`'s or a `Refusal`'s sentence, are answered as they are. `calls`, the server's
    webhooks' calls, checks a webhook's address and is told of each one made or deleted."""
    core = AccessTools(served, calls)
    names: set[str] = set()
    tool = partial(builder_tool, mcp, names, (ValueError, Refusal))

    @tool(
        name=SHARE_APP,
        title="Share an app",
        annotations=idempotent(WRITES),
        description="Share a published app as one of its roles: with an email, which waits until "
        f"they sign in with it and accept it, or with one of the person's groups. {WHEN_ASKED}",
    )
    async def share_app(
        app: App,
        role: Annotated[
            str | None,
            Field(description="Leave it out when the app has one role or none."),
        ] = None,
        email: Annotated[str | None, Field(description="Such as ana@example.com.")] = None,
        group: str | None = None,
    ) -> CallToolResult:
        return await core.share_app(app, role=role, email=email, group=group)

    @tool(
        name=REVOKE_SHARE,
        title="Revoke a share",
        # It takes away access the person gave: destructive, in MCP's meaning.
        annotations=idempotent(DESTROYS),
        description="Take an app back from a member or a group, or cancel a share not yet "
        f"accepted, as build_app's builder.overview() lists them. {WHEN_ASKED}",
    )
    async def revoke_share(
        app: App,
        who: Annotated[
            str | None,
            Field(description="A member's login, or the email of a share not yet accepted."),
        ] = None,
        role: Annotated[
            str | None, Field(description="Only this role. Leave it out for every role.")
        ] = None,
        group: str | None = None,
    ) -> CallToolResult:
        return await core.revoke_share(app, who=who, role=role, group=group)

    @mcp.resource(
        token_panel_uri(),
        name="Cliquet token",
        description="Where the person creates an API token, and sees its secret.",
        mime_type=views.MIME_TYPE,
    )
    def token_panel() -> str:
        return token_panel_html()

    @tool(
        name=CREATE_TOKEN,
        title="Create a token",
        annotations=WRITES,
        meta={"ui": {"resourceUri": token_panel_uri()}},
        description="Create an API token for an agent that runs on its own, limited to apps, one "
        f"role in each, or to one of the person's groups. {WHEN_ASKED}",
    )
    async def create_token(
        name: _NAME,
        apps: list[TokenApp] | None = None,
        days: _DAYS = None,
        group: str | None = None,
    ) -> CallToolResult:
        return await core.create_token(name, apps=apps, days=days, group=group)

    @tool(
        name=ISSUE_TOKEN,
        title="Create a token from the panel",
        annotations=WRITES,
        meta={"ui": {"visibility": ["app"]}},
    )
    async def issue_token(
        name: str,
        apps: list[TokenApp] | None = None,
        days: int = api_tokens.DEFAULT_DAYS,
        group: str | None = None,
    ) -> CallToolResult:
        """Used by the panel create_token shows. Don't call it yourself."""
        return await core.issue_token(name, apps=apps, days=days, group=group)

    @tool(
        name=LIST_TOKENS,
        title="List your tokens",
        annotations=READS,
        description="List the person's API tokens: where each works, when it was made, last "
        "used and expires, and which token made it.",
    )
    async def list_tokens() -> CallToolResult:
        return await core.list_tokens()

    @tool(
        name=REVOKE_TOKEN,
        title="Revoke a token",
        # It takes away access the person gave: destructive, in MCP's meaning.
        annotations=idempotent(DESTROYS),
        description="Revoke one of the person's API tokens, and the tokens it made, at once. "
        f"{WHEN_ASKED}",
    )
    async def revoke_token(
        token_id: Annotated[str, Field(description=f"Its tok_ id, from {LIST_TOKENS}.")],
    ) -> CallToolResult:
        return await core.revoke_token(token_id)

    @tool(
        name=CREATE_WEBHOOK,
        title="Create a webhook",
        annotations=WRITES,
        description="Have an app call a runner's https:// address when a role has work. The "
        f"answer shows the calls' secret once. {WHEN_ASKED}",
    )
    async def create_webhook(
        app: App,
        url: str,
        role: Annotated[
            str | None, Field(description="Leave it out when the app has one role or none.")
        ] = None,
    ) -> CallToolResult:
        return await core.create_webhook(app, url=url, role=role)

    @tool(
        name=LIST_WEBHOOKS,
        title="List an app's webhooks",
        annotations=READS,
        description="List an app's webhooks, with how each one's last call went.",
    )
    async def list_webhooks(app: App) -> CallToolResult:
        return await core.list_webhooks(app)

    @tool(
        name=DELETE_WEBHOOK,
        title="Delete a webhook",
        annotations=idempotent(DESTROYS),
        description=f"Delete one of an app's webhooks. {WHEN_ASKED}",
    )
    async def delete_webhook(
        app: App,
        webhook_id: Annotated[str, Field(description=f"Its wh_ id, from {LIST_WEBHOOKS}.")],
    ) -> CallToolResult:
        return await core.delete_webhook(app, webhook_id)

    return frozenset(names)


def _audience(
    name: str, given: str | None, group: str | None, missing: Callable[[str], str]
) -> str | None:
    """The group a share or a revoke names instead of `name`, an email or a member, as
    `either_group` reads it, or None for `name`. A token limited to a group shares with that
    group alone: it may not name `name`, and any other group is missing to it, as `missing`
    says of a group. Raises `Refusal` or `ToolError` with the sentence that says why not."""
    group = either_group(name, given, group)
    own = token_group()
    if own is not None and group is None:
        raise ToolError(
            f"This token is limited to the group {own}: it shares only with that group. Give "
            f"group instead of {name}."
        )
    if own is not None and group != own:
        assert group is not None
        raise ToolError(missing(group))
    return group


def _not_a_member(group: str) -> str:
    """Why an app isn't shared with a group the person isn't a member of, as
    `Database.share_with_group` refuses it, whether or not it exists."""
    return f"You aren't a member of a group named {group}: only its members share with it."


def _not_shared(app: str, group: str, held: str) -> str:
    """Why a group holds nothing of an app to take back, whether or not it exists."""
    return f"{app} isn't shared with the group {group}{held}: nothing was taken back."


def _through(held: list[HeldRole]) -> str:
    """The roles groups give someone, such as "as staff through the group family"."""
    return listed(
        [
            f"as {role_label(one.role)} through the group{'s' if len(one.groups) > 1 else ''} "
            f"{listed(list(one.groups))}"
            for one in held
        ]
    )


def _iso(at: datetime | None) -> str | None:
    """A time as ISO text, or None."""
    return None if at is None else at.isoformat()


def _asked(limit: TokenLimit) -> dict[str, str]:
    """One app of a token the panel creates, as `create_token` and `issue_token` take it."""
    app = {"app": f"{limit.login}/{limit.name}"}
    return app if limit.role == NO_ROLE else {**app, "role": limit.role}


def _made(info: TokenInfo, secret: str, where: dict[str, Any], base_url: str) -> CallToolResult:
    """The answer to a token for everywhere that made a token: its secret, this once, and
    where it works: its apps' addresses, or for a group's, the person's endpoint."""
    addresses = [one["address"] for one in where["addresses"]] or [me_address(base_url)]
    # A token made here always expires.
    assert info.expires_at is not None
    text = (
        f"Made the token {info.name}, {info.public_id}. This is the only time its secret is "
        f"shown: {secret}\n\n"
        f"{where['label']}, at {', '.join(addresses)}, until {api_tokens.expiry(info.expires_at)}. "
        "The agent sends it as `Authorization: Bearer <secret>` with every request there. Give "
        "it only to that agent: it goes when the token you call with is revoked."
    )
    return answer(text, _made_data(info, secret, where))


def _made_data(info: TokenInfo, secret: str, where: dict[str, Any]) -> dict[str, Any]:
    """What a new token's answer holds: its name, its id, its secret, where it works and when
    it expires."""
    return {
        "name": info.name,
        "token_id": info.public_id,
        "token": secret,
        "where": where,
        "expires_at": _iso(info.expires_at),
    }
