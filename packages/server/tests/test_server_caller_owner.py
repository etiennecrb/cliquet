"""An app's code reads whether the app's owner makes a call, through a real sandbox: so an
action only the owner may take refuses everyone else, the owner's own agents limited to the
app included, while the owner's assistant and their sign-in on the web are the owner."""

import anyio
from mcp import types
from starlette.applications import Starlette

from cliquet_server.me import RUN

from .server_helpers import (
    NOW,
    a_shop_member,
    app_client,
    app_token,
    at_app,
    program_value,
    signed_in,
    texts,
)

# Code added to the stock example: a query and an action that answer `ctx.caller.owner`.
OWNER = b'''

@shop.query(roles=["owner", "staff"])
def is_owner(ctx: QueryContext) -> bool:
    """Whether the app's owner makes the call."""
    return ctx.caller.owner


@shop.action(roles=["owner", "staff"])
def owner_only(ctx: ActionContext) -> bool:
    """Change nothing, for the app's owner only."""
    if not ctx.caller.owner:
        raise Refused("Only the app's owner may do this.")
    return True
'''
READ, WRITE = "app.is_owner()", "app.owner_only()"
REFUSED = "Only the app's owner may do this."


def _publish(server: Starlette) -> None:
    apps = server.state.apps
    code = apps.repo("etienne", "shop").code()
    code["app.py"] += OWNER
    apps.publish("etienne", "shop", code, note="Owner only")


async def _at_the_app(address: str, token: str) -> list[types.CallToolResult]:
    """The answers to READ then WRITE at the app's own address, with a limited token."""
    async with app_client(address, "/apps/etienne/shop/mcp", token) as client:
        return [await at_app(client, READ), await at_app(client, WRITE)]


async def _on_me(address: str, token: str, role: str) -> list[types.CallToolResult]:
    """The answers to READ then WRITE through the person's endpoint, as `role`."""
    async with app_client(address, "/me/mcp", token) as client:
        shop = {"app": "etienne/shop", "role": role}
        return [await client.call_tool(RUN, {**shop, "code": code}) for code in (READ, WRITE)]


def _refused(answer: types.CallToolResult) -> bool:
    return answer.is_error and REFUSED in " ".join(texts(answer))


def test_the_owner_s_assistant_and_sign_in_are_the_owner(server: Starlette, address: str) -> None:
    _publish(server)
    etienne = server.state.apps.database.person_by_login("etienne")
    assert etienne is not None
    everywhere = server.state.apps.database.create_token(etienne.id, "Laptop", NOW)[1]
    # The development sign-in, as an assistant connects, in either of the owner's roles, and
    # a token for all the owner's apps.
    for token, role in (("dev", "owner"), ("dev", "staff"), (everywhere, "staff")):
        answers = anyio.run(_on_me, address, token, role)
        assert [program_value(answer) for answer in answers] == [True, True]
    # So is the owner on the web.
    called = {"kind": "query", "name": "is_owner"}
    asked = {"method": "tools/call", "params": {"name": "screen_call", "arguments": called}}
    with signed_in(server) as client:
        answer = client.post("/apps/etienne/shop/owner/rpc", json=asked).json()
    assert answer["structuredContent"]["result"] is True


def test_a_token_limited_to_the_app_is_never_the_owner(server: Starlette, address: str) -> None:
    _publish(server)
    # The owner's own token, limited to the app, even in the role named owner.
    read, write = anyio.run(_at_the_app, address, app_token(server, "owner"))
    assert program_value(read) is False and _refused(write)


def test_a_member_is_never_the_owner(server: Starlette, address: str) -> None:
    _publish(server)
    sam = a_shop_member(server, "staff")
    everywhere = server.state.apps.database.create_token(sam.id, "Laptop", NOW)[1]
    read, write = anyio.run(_on_me, address, everywhere, "staff")
    assert program_value(read) is False and _refused(write)
