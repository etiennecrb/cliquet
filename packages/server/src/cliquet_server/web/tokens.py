"""The settings' API tokens tab: the signed-in person's tokens, the form that makes one, and
the one it made, shown this once."""

from collections import Counter
from datetime import datetime, timedelta
from functools import partial
from typing import Any

import anyio
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from cliquet_server import person_tokens
from cliquet_server import tokens as api_tokens
from cliquet_server.addresses import limit_value
from cliquet_server.db import PersonInfo, TokenInfo, TokenLimit
from cliquet_server.roles import NO_ROLE

from .common import Site, form_value, readable_time, to_login

# The place of a token that works everywhere, in the tokens form.
_EVERYWHERE = "everywhere"
# The lifetimes the Tokens form offers, by the value it sends: one that never expires last.
_NEVER = "never"
_LIFETIMES = {str(days): f"{days} days" for days in api_tokens.LIFETIMES} | {_NEVER: "Never"}
# How soon a token's expiry is marked on the Tokens page: a 7-day token from the start.
_SOON = timedelta(days=7)
_CHOOSE = "Choose where the token works: everywhere, or a role in each app it is for."
_GROUP_ALONE = "A token works for one group, or for the apps you choose, or everywhere: not more."
# What the tab says after a form: a fixed sentence for each code, so an address can't put words
# of its own on a page of Cliquet's.
_TOKEN_NOTICES = {
    "revoked": "Token revoked. It no longer works.",
    "missing": "There is no such token.",
}


class TokenPages:
    """The API tokens tab and its forms, for the signed-in person."""

    def __init__(self, site: Site) -> None:
        self.site = site
        self.apps = site.apps
        self.settings = site.settings
        self.auth = site.auth

    async def tokens(self, request: Request) -> Response:
        """The person's API tokens, and the form that makes one: filled in with the name, the
        roles or the group and the lifetime the address gives, as `filled_tokens_link` writes
        it."""
        person = await self.auth.person(request)
        if person is None:
            return to_login(request)
        query = request.query_params
        notice = _TOKEN_NOTICES.get(query.get("notice") or "", "")
        return await self._tokens_page(
            request,
            person,
            notice=notice,
            only=query.get("app") or None,
            name=query.get("name", "")[: api_tokens.MAX_NAME],
            chosen=frozenset(query.getlist("limit")),
            group=query.get("group") or None,
            days=query.get("days", ""),
        )

    async def make_token(self, request: Request) -> Response:
        """Make a named token, and show it this once."""
        posted = await self.site.posted(request)
        if isinstance(posted, Response):
            return posted
        person, form = posted
        only = form_value(form.get("only")) or None
        places = await person_tokens.places(self.apps, person, only)
        # The person chooses where it works: never everywhere by default.
        wanted = [form_value(one) for one in form.getlist("limit")]
        # A group's token instead, never from an app's page.
        group = None if only else form_value(form.get("group")) or None
        # From an app's page, a role of that app: never everywhere.
        chosen = _CHOOSE if only and _EVERYWHERE in wanted else _chosen_limits(places, wanted)
        if group is not None:
            chosen = _GROUP_ALONE if any(wanted) else None
        days = form_value(form.get("days")) or str(api_tokens.DEFAULT_DAYS)
        name = form_value(form.get("name"))
        # A refused form comes back as the person filled it.
        again = partial(
            self._tokens_page,
            request,
            person,
            status=400,
            only=only,
            places=places,
            name=name[: api_tokens.MAX_NAME],
            chosen=frozenset(wanted),
            group=group,
            days=days,
        )
        if isinstance(chosen, str) or days not in _LIFETIMES:
            return await again(
                notice=chosen if isinstance(chosen, str) else "Choose when the token expires."
            )
        try:
            info, token = await person_tokens.create_token(
                self.apps,
                person,
                name,
                chosen,
                days=None if days == _NEVER else int(days),
                group=group,
            )
        except ValueError as error:
            return await again(notice=str(error))
        made = {
            "name": info.name,
            "token": token,
            "prefix": api_tokens.PREFIX,
            "where": person_tokens.where(self.settings.base_url, info.limits, info.group),
            "expires": readable_time(info.expires_at.isoformat()) if info.expires_at else "",
        }
        return await self._tokens_page(request, person, made=made, only=only, places=places)

    async def revoke_token(self, request: Request) -> Response:
        """Revoke one of the person's tokens."""
        posted = await self.site.posted(request)
        if isinstance(posted, Response):
            return posted
        person, _form = posted
        revoked = await anyio.to_thread.run_sync(
            self.apps.database.revoke_token, person.id, request.path_params["token_id"]
        )
        notice = "revoked" if revoked is not None else "missing"
        return RedirectResponse(f"/tokens?notice={notice}", status_code=303)

    async def _tokens_page(
        self,
        request: Request,
        person: PersonInfo,
        *,
        notice: str = "",
        made: dict[str, Any] | None = None,
        status: int = 200,
        only: str | None = None,
        places: list[person_tokens.Place] | None = None,
        name: str = "",
        chosen: frozenset[str] = frozenset(),
        group: str | None = None,
        days: str = "",
    ) -> Response:
        database = self.apps.database
        listed = await anyio.to_thread.run_sync(database.tokens, person.id)
        # The groups a token may be limited to: those the person accepted.
        groups = [
            one.name
            for one in await anyio.to_thread.run_sync(database.groups, person.id)
            if one.accepted
        ]
        now = self.apps.now()
        days = days if days in _LIFETIMES else str(api_tokens.DEFAULT_DAYS)
        # How many tokens each token made: a name is the person's one token of that name.
        makes = Counter(one.made_by for one in listed)
        if places is None:
            places = await person_tokens.places(self.apps, person, only)
        # From an app's page: the roles of that app only, and the person picks one.
        app_places = [place for place in places if place.app == only] if only else []
        if only and not app_places and not notice:
            notice = "You can't make a token for that app: you don't use it, or it is starting."
        context = {
            "here": "/tokens",
            "notice": notice[:300],
            "made": made,
            "max_name": api_tokens.MAX_NAME,
            "name": name,
            "only": only if app_places else None,
            "places": [_place_choices(place, chosen) for place in app_places or places],
            "everywhere": _EVERYWHERE,
            # From an app's page, a role of that app: never a group.
            "groups": [] if app_places else groups,
            "group": group,
            "lifetimes": [
                {"value": value, "label": label, "selected": value == days}
                for value, label in _LIFETIMES.items()
            ],
            "tokens": [
                {
                    "id": one.id,
                    "name": one.name,
                    "public_id": one.public_id,
                    "made": readable_time(one.created_at.isoformat()),
                    "used": readable_time(one.last_used_at.isoformat()) if one.last_used_at else "",
                    **_expiry(one, now),
                    "where": person_tokens.where(self.settings.base_url, one.limits, one.group),
                    "made_by": one.made_by,
                    "confirm": _revoke_question(one.name, makes[one.name]),
                }
                for one in listed
            ],
        }
        response = await self.site.console(request, person, "tokens.html", context, status=status)
        # The page may hold a token: no cache keeps it.
        response.headers["Cache-Control"] = "no-store"
        return response


def _revoke_question(name: str, made: int) -> str:
    """What revoking a token asks first: with the tokens it made, which go with it."""
    if not made:
        return f"Revoke {name}? Anything that uses it stops working at once."
    tokens = "the token" if made == 1 else f"the {made} tokens"
    return f"Revoke {name} and {tokens} it made? Anything that uses them stops working at once."


def _place_choices(place: person_tokens.Place, chosen: frozenset[str]) -> dict[str, Any]:
    """A place in the tokens form: its app, and a choice for each of the person's roles, the
    one in `chosen` selected."""
    roles = [
        {
            "value": limit_value(limit),
            "label": "Without a role" if limit.role == NO_ROLE else f"As {limit.role}",
            "selected": limit_value(limit) in chosen,
        }
        for limit in place.limits
    ]
    return {"app": place.app, "roles": roles, "chosen": any(one["selected"] for one in roles)}


def _expiry(token: TokenInfo, now: datetime) -> dict[str, Any]:
    """When a token expires, as the Tokens page shows it: empty for one that never does, and
    whether it expired or soon will."""
    at = token.expires_at
    return {
        "expires": readable_time(at.isoformat()) if at else "",
        "expired": token.expired(now),
        "soon": at is not None and now < at <= now + _SOON,
    }


def _chosen_limits(
    places: list[person_tokens.Place], wanted: list[str]
) -> tuple[TokenLimit, ...] | str | None:
    """The limits a person chose in the tokens form, None for everywhere, or why the choice
    is refused. Each app's own field sends one of its roles, or nothing. The database refuses
    two roles in one app."""
    wanted = [value for value in wanted if value]
    roles = {limit_value(one): one for place in places for one in place.limits}
    if wanted == [_EVERYWHERE]:
        return None
    if _EVERYWHERE in wanted:
        return "A token works everywhere, or only for the apps you choose: not both."
    if not wanted or any(value not in roles for value in wanted):
        return _CHOOSE
    return tuple(roles[value] for value in wanted)
