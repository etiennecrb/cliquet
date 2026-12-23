"""Where people and agents reach Cliquet: the MCP address of an app and of a person, the links to
the console's API tokens page, and how to connect an agent on the server's own machine."""

from collections.abc import Sequence
from urllib.parse import urlencode, urlsplit

from cliquet_server.db import TokenLimit
from cliquet_server.settings import Settings, is_local


def app_address(base_url: str, login: str, name: str) -> str:
    """The MCP address of an app, for an agent that runs on its own with a limited token."""
    return f"{base_url}/apps/{login}/{name}/mcp"


def me_address(base_url: str) -> str:
    """The person's own MCP address, for their assistant: every app they may use."""
    return f"{base_url}/me/mcp"


# The name a coding agent on the server's own machine gives Cliquet, and the token it signs in
# with under the development login, which takes any token that isn't Cliquet's own.
LOCAL_AGENT = "cliquet"
DEV_TOKEN = "dev"
# Where uv gets the server from, for a first try on a person's own machine.
SERVER_SOURCE = "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server"
# The port `cliquet-server start` and `cliquet-server mcp` take when given none.
LOCAL_PORT = 8800


def local_agents(settings: Settings, *, bridged: bool) -> dict[str, tuple[str, str]] | None:
    """How to connect Claude Code and Codex on the server's own machine, under the development
    login at a local address, as what to do and what to paste for each. With `bridged`, on a
    server that `cliquet-server start` runs, it is the command that adds `cliquet-server mcp`,
    which starts that server when it doesn't run; else the server's own address, with the
    development token. None elsewhere."""
    if settings.auth != "dev" or not is_local(settings.base_url):
        return None
    run = "Run this command in a terminal:"
    if not bridged:
        address = me_address(settings.base_url)
        header = f'--header "Authorization: Bearer {DEV_TOKEN}"'
        lines = (
            f"[mcp_servers.{LOCAL_AGENT}]\n"
            f'url = "{address}"\n'
            f'http_headers = {{ Authorization = "Bearer {DEV_TOKEN}" }}'
        )
        return {
            "Claude Code": (
                run,
                f"claude mcp add --transport http {LOCAL_AGENT} {address} {header}",
            ),
            "Codex": ("Add these lines to ~/.codex/config.toml:", lines),
        }
    port = urlsplit(settings.base_url).port or 80
    # `--refresh`: uv gets the newest server each time the agent starts.
    bridge = f'uvx --refresh --from "{SERVER_SOURCE}" cliquet-server mcp'
    if port != LOCAL_PORT:
        bridge += f" --port {port}"
    return {
        "Claude Code": (run, f"claude mcp add {LOCAL_AGENT} -- {bridge}"),
        "Codex": (run, f"codex mcp add {LOCAL_AGENT} -- {bridge}"),
    }


def tokens_link(login: str, name: str) -> str:
    """The path of the tokens page that makes a token limited to one app."""
    return f"/tokens?app={login}/{name}"


def filled_tokens_link(
    name: str, limits: Sequence[TokenLimit], days: int, *, group: str | None = None
) -> str:
    """The path of the tokens page with its form filled in: the token's name, the role in
    each of its apps or its group, and how many days it works, for the person to make it."""
    chosen = [("limit", limit_value(one)) for one in limits]
    if group is not None:
        chosen.append(("group", group))
    return f"/tokens?{urlencode([('name', name), *chosen, ('days', days)], safe='/')}"


def limit_value(limit: TokenLimit) -> str:
    """One app a limited token works for, and its role there, as the tokens form sends it:
    login/name/role."""
    return f"{limit.login}/{limit.name}/{limit.role}"
