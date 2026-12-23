"""What Cliquet says of its API tokens: what one is limited to, why one is refused, and what to do
next. On a server with no web sign-in, whoever gives the tokens is named instead of the console."""

from datetime import datetime

from cliquet.tools import listed
from cliquet_server import tokens
from cliquet_server.addresses import app_address, me_address, tokens_link
from cliquet_server.db import TokenLimit
from cliquet_server.roles import NO_ROLE
from cliquet_server.settings import Settings, has_web_sign_in


def token_giver(settings: Settings) -> str | None:
    """Who gives a person a new token on a server with no web sign-in, as a sentence names
    them: the app it is embedded in, or whoever gave them theirs. None where they make one
    on the console's API tokens page."""
    if has_web_sign_in(settings):
        return None
    if settings.auth == "embed":
        return "the app this server is embedded in"
    return "whoever gives you your tokens"


def invalid_token(needs: str) -> str:
    """Why a token that is no token, or no longer one, is refused, and what its place `needs`,
    as `needs_token` or `needs_limited_token` says it."""
    return f"The token is invalid or was revoked. {needs}"


def expired_token(settings: Settings, at: datetime) -> str:
    """Why an expired token is refused, wherever it is sent, and where to get another."""
    giver = token_giver(settings)
    if giver is not None:
        return f"This token expired on {tokens.expiry(at)}: ask {giver} for another."
    return f"This token expired on {tokens.expiry(at)}: make another at {settings.base_url}/tokens."


def maker_expiring(settings: Settings, at: datetime) -> str:
    """Why a token that expires within the shortest lifetime makes no token, and where to
    get a new one."""
    giver = token_giver(settings)
    get = (
        f"make a new token at {settings.base_url}/tokens"
        if giver is None
        else f"ask {giver} for a new one"
    )
    return (
        f"The token you call with expires on {tokens.expiry(at)}, sooner than the shortest "
        f"lifetime of {tokens.LIFETIMES[0]} days: {get}, and call with it."
    )


def limit_label(limit: TokenLimit) -> str:
    """One app a limited token works for, and its role there, as a person reads it."""
    app = f"{limit.login}/{limit.name}"
    return app if limit.role == NO_ROLE else f"{app} as {limit.role}"


def limits_label(limits: tuple[TokenLimit, ...]) -> str:
    """The apps a limited token works for, each with its role, as a person reads them."""
    return listed([limit_label(limit) for limit in limits])


def limited_elsewhere(settings: Settings, limits: tuple[TokenLimit, ...]) -> str:
    """Why a limited token is refused anywhere but its apps' endpoints, and what reaches the
    rest."""
    addresses = ", ".join(app_address(settings.base_url, one.login, one.name) for one in limits)
    at = "at" if len(limits) == 1 else "each at its own address,"
    said = f"This token is limited to {limits_label(limits)}, {at} {addresses}"
    return f"{said}: {_reach_the_rest(settings)}"


def group_elsewhere(settings: Settings, group: str) -> str:
    """Why a token limited to a group is refused at an app's own address, where it works,
    and what reaches the rest."""
    works = me_address(settings.base_url)
    said = f"This token is limited to the group {group}, at {works} only"
    return f"{said}: {_reach_the_rest(settings)}"


def group_refuses(group: str, tool: str) -> str:
    """Why the person's endpoint refuses `tool` to a token limited to a group: what such a
    token is for."""
    return (
        f"This token is limited to the group {group}: it uses the apps the group shares, builds "
        f"apps for the group and shares them with it, nothing else. {tool} isn't open to it: the "
        "person calls it from an assistant with a token for everywhere."
    )


def _reach_the_rest(settings: Settings) -> str:
    """What reaches the apps a limited token doesn't: a token for everywhere from whoever gives
    them, on a server with no web sign-in, else an assistant or another token."""
    giver, everywhere = token_giver(settings), me_address(settings.base_url)
    if giver is not None:
        return (
            f"ask {giver} for a token for everywhere, which works at {everywhere}, "
            "to reach the rest."
        )
    return (
        f"connect an assistant at {everywhere}, or make another token at "
        f"{settings.base_url}/tokens, to reach the rest."
    )


def needs_token(giver: str) -> str:
    """Why the person's endpoint refuses a request without one of Cliquet's tokens, on a
    server with no web sign-in, and who gives one: `giver`, as `token_giver` names them."""
    return f"This address takes a Cliquet API token: ask {giver} for one."


def needs_limited_token(settings: Settings, login: str, name: str) -> str:
    """Why an app endpoint refuses a request without a token limited to its app, and where
    to get one."""
    giver, everywhere = token_giver(settings), me_address(settings.base_url)
    if giver is not None:
        return (
            f"This address takes only a token limited to {login}/{name}: ask {giver} for one, "
            f"or connect an assistant at {everywhere} with a token for everywhere."
        )
    return (
        f"This address takes only a token limited to {login}/{name}: make one at "
        f"{settings.base_url}{tokens_link(login, name)}, or connect an assistant at "
        f"{everywhere}."
    )
