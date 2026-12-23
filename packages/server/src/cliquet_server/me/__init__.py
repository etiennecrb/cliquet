"""The person's own endpoint: one MCP address for every app a person may use, and for building
apps when they may.

A host that connects one endpoint, such as a self-hosted family assistant, reaches each app its
person owns or accepted through the same tools, the person's: list the apps, describe one, run
a program over its functions, show one of its views, accept or decline a share or a group, and
leave a group. Each call goes through the app's own `AppServer.call`, for the person and a role
they hold, as the app's page does, so every built-in and argument works as on the app's
endpoint. The tools never change with a publish, so a publish keeps this endpoint's
connections, and the server's instructions are Cliquet's own words: an app's instructions come
only in the answer of describing it.

A token limited to a group, for a conversation the group reads, calls only `GROUP_TOOLS`, and
reaches only the group's apps, with the roles the group gives, never as their owner. It builds
and shares only the apps it started for the group, and shares them with that group alone.

A person who may build also gets the builder's tools, and the builder's instructions after the
endpoint's own: `BuildersOnly` decides at each request, from the database. A newcomer, with no
login yet, also gets `choose_login`, as `cliquet_server.newcomers` says.

`Listing`, `Using` and `Shares` answer the person's tools for a person, and `make_me` makes the
FastMCP server, thin tools over them, with the builder's over `Builder`.
"""

from .names import (
    ACCEPT,
    ASK_FILE,
    DECLINE,
    DESCRIBE,
    LEAVE,
    LIST,
    RUN,
    SCREEN,
    SHOW,
    UPLOAD_FILE,
)
from .server import GROUP_TOOLS, INSTRUCTIONS, make_me

__all__ = [
    "ACCEPT",
    "ASK_FILE",
    "DECLINE",
    "DESCRIBE",
    "GROUP_TOOLS",
    "INSTRUCTIONS",
    "LEAVE",
    "LIST",
    "RUN",
    "SCREEN",
    "SHOW",
    "UPLOAD_FILE",
    "make_me",
]
